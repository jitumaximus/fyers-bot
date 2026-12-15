"""Manual-trading alerts (15 Dec 2026). The same file is used by fyers-bot (bot="nse") and binance-bot (bot="crypto").

An alert is one valid strategy signal, sent whether or not the paper book is free (or retired):
  - alerts.csv (append-only, ALERT_COLS): what was signalled. The website ("Alerts") and trading-lab read it.
  - alerts_status.json: live status per alert id, rewritten atomically by track(): "fresh" (still valid),
    "expired" (validity over: valid_until passed or the price ran more than valid_move_pct beyond the entry),
    "stop" / "target" (the price touched the stop / target after the signal: what a manual trade would have done).
    Status is followed for the alert's watch window (NSE: until 15:30 that day; crypto: 24 h), then frozen.
  - Telegram: alerts of the same minute go out together (one message per signal; several -> one grouped message,
    at most tg_max listed in the order given by each book's own priority, "+N more on the website").
Never raises into the caller: an alert problem must not affect trading.
Confidence (16 Dec 2026, confidence.py): with conf=<market> the alerts of one scan are held until the scan is over
(flush), then each gets its breadth (other same-strategy, same-side alerts of the scan), the market direction
(direction() -> "up" / "down"), its score from the live outcomes resolved before it (outcomes() -> rows), and only
then is written to alerts.csv and sent ("Confidence 68 · exp +0.25R · n=340 (L2)" / "Warming up (n=X)").
Settings: a small JSON file shared by both bots, {"nse": true, "crypto": true}; /alerts on|off (both) and
/alerts nse|crypto on|off. Missing file = both on.
"""
import csv
import math

import confidence
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("alerts")
IST = timezone(timedelta(hours=5, minutes=30))
ALERT_COLS = ["id", "time", "bot", "strategy", "symbol", "side", "entry", "stop", "target", "stop_pct", "size",
              "size_note", "valid_until", "valid_move_pct", "invalid_above", "invalid_below", "watch_until", "rank",
              "detail"] + confidence.CONF_COLS
KEEP_S = 48 * 3600
SCAN_QUIET_S = 8            # conf mode: a scan is over once its minute ends or no alert came for this long


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def fmt_px(x):
    if x is None:
        return "-"
    x = float(x)
    return f"{x:,.2f}" if x >= 100 else f"{x:.4f}".rstrip("0").rstrip(".") if x >= 1 else f"{x:.6g}"


def settings(path):
    try:
        d = json.loads(open(path).read())
        return {"nse": bool(d.get("nse", True)), "crypto": bool(d.get("crypto", True))}
    except Exception:  # noqa: BLE001
        return {"nse": True, "crypto": True}


def command(path, text):
    """/alerts [on|off] | /alerts nse|crypto on|off -> reply text (writes the settings file)."""
    parts = text.lower().split()[1:]
    s = settings(path)
    if not parts:
        return f"Alerts: NSE {'on' if s['nse'] else 'off'}, crypto {'on' if s['crypto'] else 'off'}.\n" \
               f"Use /alerts on|off (both) or /alerts nse|crypto on|off."
    if parts[0] in ("on", "off"):
        s["nse"] = s["crypto"] = parts[0] == "on"
    elif parts[0] in ("nse", "crypto") and len(parts) > 1 and parts[1] in ("on", "off"):
        s[parts[0]] = parts[1] == "on"
    else:
        return "Use /alerts on|off (both) or /alerts nse|crypto on|off."
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(s, fh)
    os.replace(tmp, path)
    return f"Alerts: NSE {'on' if s['nse'] else 'off'}, crypto {'on' if s['crypto'] else 'off'}."


class Alerts:
    def __init__(self, send, data_dir, bot, settings_path, tg_max=8, short=None, site="mintoro.app", conf=None,
                 direction=None, outcomes=None):
        self.send, self.bot, self.settings_path = send, bot, str(settings_path)
        self.direction = direction or (lambda: "")
        self.outcomes = outcomes or (lambda: [])
        self.pending = []           # conf mode: alerts of the scan in progress (scored + written at flush)
        self.short = short or (lambda s: s)
        self.csv = os.path.join(str(data_dir), "alerts.csv")
        self.status_file = os.path.join(str(data_dir), "alerts_status.json")
        self.tg_max, self.site = tg_max, site
        self.queue, self.q_minute, self.q_last = [], None, 0.0
        self.lock = threading.Lock()
        self.live = {}          # id -> alert row (floats) for the last KEEP_S
        self.status = {}        # id -> {"status", "updated", "hi", "lo", "hit_at"}
        self.conf = None
        self._load()
        if conf:
            try:
                self.conf = confidence.Confidence(conf, confidence.read_rows(self.csv))
            except Exception as e:  # noqa: BLE001
                log.warning("confidence history: %s", e)
                self.conf = confidence.Confidence(conf)

    # ---------- state ----------
    def _load(self):
        try:
            self.status = json.loads(open(self.status_file).read())
        except Exception:  # noqa: BLE001
            self.status = {}
        try:
            cut = time.time() - KEEP_S
            self._upgrade_header()
            with open(self.csv, newline="") as fh:
                for r in csv.DictReader(fh):
                    t = datetime.fromisoformat(r["time"]).timestamp()
                    if t >= cut:
                        self.live[r["id"]] = self._parse(r)
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            log.warning("alerts.csv load: %s", e)

    def _upgrade_header(self):
        """An alerts.csv written before new columns were added gets them (empty) so appended rows line up."""
        with open(self.csv, newline="") as fh:
            rd = csv.DictReader(fh)
            if rd.fieldnames == ALERT_COLS:
                return
            rows = list(rd)
        tmp = self.csv + ".tmp"
        with open(tmp, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=ALERT_COLS, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        os.replace(tmp, self.csv)
        log.info("alerts.csv: header upgraded (%d rows)", len(rows))

    @staticmethod
    def _parse(r):
        a = dict(r)
        for k in ("entry", "stop", "target", "invalid_above", "invalid_below"):
            a[k] = _f(r.get(k))
        for k in ("time", "valid_until", "watch_until"):
            a[k + "_ts"] = datetime.fromisoformat(r[k]).timestamp() if r.get(k) else None
        return a

    def enabled(self):
        return settings(self.settings_path).get(self.bot, True)

    # ---------- new alert ----------
    def add(self, a):
        """a: dict with ALERT_COLS keys (time/valid_until/watch_until as aware datetimes, prices as floats). Returns the
        id, or None if it was a duplicate / failed."""
        try:
            with self.lock:
                if a["id"] in self.live:
                    return None
                row = {k: a.get(k, "") for k in ALERT_COLS}
                for k in ("time", "valid_until", "watch_until"):
                    if hasattr(row[k], "isoformat"):
                        row[k] = row[k].astimezone(IST).isoformat(timespec="seconds")
                row = {k: ("" if v is None else v) for k, v in row.items()}
                if self.conf is not None:              # scored with the rest of its scan at flush
                    if self.pending and row["time"][:16] != self.pending[-1]["time"][:16]:
                        self._finish_scan()
                    self.pending.append(row)
                else:
                    self._write([row])
                p = self._parse({k: str(v) for k, v in row.items()})
                self.live[a["id"]] = p
                self.status[a["id"]] = {"status": "fresh", "updated": row["time"], "hi": p["entry"], "lo": p["entry"],
                                        "hit_at": None}
                self._save_status()
                if self.conf is not None:
                    self.q_last = time.time()
                elif self.enabled():
                    minute = row["time"][:16]
                    if self.queue and minute != self.q_minute:
                        self._flush_locked()
                    self.queue.append(p)
                    self.q_minute, self.q_last = minute, time.time()
            log.info("ALERT %s %s %s entry %s stop %s", a["strategy"], a["side"], a["symbol"], a["entry"], a["stop"])
            return a["id"]
        except Exception as e:  # noqa: BLE001
            log.warning("alert not recorded: %s", e)
            return None

    def _write(self, rows):
        new = not os.path.exists(self.csv)
        with open(self.csv, "a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=ALERT_COLS, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerows(rows)

    def _finish_scan(self):
        """conf mode: breadth, market direction and score for the pending scan; write; queue for Telegram."""
        rows, self.pending = self.pending, []
        if not rows:
            return
        try:
            d = self.direction() or ""
        except Exception as e:  # noqa: BLE001
            log.warning("alert market direction: %s", e)
            d = ""
        try:
            br = confidence.scan_breadth(rows)
            outs = list(self.outcomes())
            for r in rows:
                r.update(mkt_dir=d, breadth=br[r["id"]])
                r.update(self.conf.score(r, outs))
        except Exception as e:  # noqa: BLE001
            log.warning("alert confidence: %s", e)
        self._write(rows)
        for r in rows:
            p = self.live.get(r["id"])
            if p is not None:
                p.update({k: r.get(k, "") for k in confidence.CONF_COLS})
        if self.enabled():
            if self.queue and rows[0]["time"][:16] != self.q_minute:
                self._flush_locked()
            self.queue += [self.live[r["id"]] for r in rows if r["id"] in self.live]
            self.q_minute = rows[0]["time"][:16]
            self._flush_locked()

    # ---------- Telegram ----------
    def flush(self, force=False):
        """Send what is queued once its minute is over (or 4 s after the last alert). Call often."""
        try:
            with self.lock:
                if self.pending and (force or time.time() - self.q_last >= SCAN_QUIET_S or
                                     datetime.now(IST).isoformat()[:16] != self.pending[-1]["time"][:16]):
                    self._finish_scan()
                if self.queue and (force or time.time() - self.q_last >= 4 or
                                   datetime.now(IST).isoformat()[:16] != self.q_minute):
                    self._flush_locked()
        except Exception as e:  # noqa: BLE001
            log.warning("alert flush: %s", e)

    def _flush_locked(self):
        q, self.queue = self.queue, []
        if not q:
            return
        try:
            self.send(self.text_one(q[0]) if len(q) == 1 else self.text_group(q))
        except Exception as e:  # noqa: BLE001
            log.warning("alert telegram: %s", e)

    def _until(self, a):
        t = datetime.fromtimestamp(a["valid_until_ts"], IST).strftime("%H:%M") if a.get("valid_until_ts") else "?"
        lim = a["invalid_above"] if a["side"] == "LONG" else a["invalid_below"]
        return f"valid until {t} IST or {'above' if a['side'] == 'LONG' else 'below'} {fmt_px(lim)}"

    def _levels(self, a):
        tgt = f" · target {fmt_px(a['target'])}" if a.get("target") is not None else " · no target (trail)"
        return f"entry {fmt_px(a['entry'])} · stop {fmt_px(a['stop'])} ({a['stop_pct']}%){tgt}"

    @staticmethod
    def _conf(a, sep="\n"):
        c = confidence.label(a)
        return f"{sep}{c}" if c else ""

    def text_one(self, a):
        t = datetime.fromtimestamp(a["time_ts"], IST).strftime("%H:%M:%S")
        return (f"🔔 ALERT {a['strategy']} · {'🟢 LONG' if a['side'] == 'LONG' else '🔴 SHORT'} {self.short(a['symbol'])}\n"
                f"{t} IST · {self._levels(a)}{self._conf(a)}\n"
                f"Size: {a['size_note']}\n{self._until(a)}")

    def text_group(self, q):
        t = datetime.fromtimestamp(q[0]["time_ts"], IST).strftime("%H:%M")
        lines = [f"🔔 {len(q)} ALERTS {t} IST"]
        for a in q[:self.tg_max]:
            lines.append(f"\n{a['strategy']} · {'🟢 LONG' if a['side'] == 'LONG' else '🔴 SHORT'} {self.short(a['symbol'])}\n"
                         f"{self._levels(a)}{self._conf(a)}\nSize: {a['size_note']} · {self._until(a)}")
        if len(q) > self.tg_max:
            lines.append(f"\n+{len(q) - self.tg_max} more on the website ({self.site})")
        return "\n".join(lines)

    # ---------- live status ----------
    def watched(self, now=None):
        """Symbols of the alerts whose status is still followed."""
        now = now or time.time()
        return sorted({a["symbol"] for i, a in self.live.items() if self._open(i, a, now)})

    def _open(self, i, a, now):
        st = (self.status.get(i) or {}).get("status")
        return st in (None, "fresh", "expired") and a.get("watch_until_ts") and now <= a["watch_until_ts"]

    def track(self, prices, now=None):
        """prices: {symbol: last price} (symbols as in alerts.csv)."""
        try:
            now = now or time.time()
            changed = False
            with self.lock:
                for i, a in list(self.live.items()):
                    if a["time_ts"] < now - KEEP_S:
                        self.live.pop(i, None)
                        continue
                    if not self._open(i, a, now):
                        continue
                    px = prices.get(a["symbol"])
                    s = self.status.setdefault(i, {"status": "fresh", "hi": a["entry"], "lo": a["entry"],
                                                   "hit_at": None})
                    old = s["status"]
                    if px:
                        s["hi"] = max(s.get("hi") or px, px)
                        s["lo"] = min(s.get("lo") or px, px)
                    s["status"] = self.judge(a, s, now)
                    if s["status"] in ("stop", "target") and old not in ("stop", "target"):
                        s["hit_at"] = datetime.fromtimestamp(now, IST).isoformat(timespec="seconds")
                    if s["status"] != old or px:
                        s["updated"] = datetime.fromtimestamp(now, IST).isoformat(timespec="seconds")
                        changed = True
                for i in [i for i in self.status if i not in self.live]:
                    self.status.pop(i, None)
                    changed = True
                if changed:
                    self._save_status()
        except Exception as e:  # noqa: BLE001
            log.warning("alert track: %s", e)

    @staticmethod
    def judge(a, s, now):
        hi, lo, long_ = s.get("hi"), s.get("lo"), a["side"] == "LONG"
        if hi is not None and lo is not None:
            stop_hit = lo <= a["stop"] if long_ else hi >= a["stop"]
            tgt = a.get("target")
            tgt_hit = tgt is not None and (hi >= tgt if long_ else lo <= tgt)
            if stop_hit and tgt_hit:            # both inside one poll gap: keep what was seen first
                return s["status"] if s.get("status") in ("stop", "target") else "stop"
            if stop_hit:
                return "stop"
            if tgt_hit:
                return "target"
            ran = hi > a["invalid_above"] if long_ and a.get("invalid_above") else \
                lo < a["invalid_below"] if not long_ and a.get("invalid_below") else False
            if ran or s.get("status") == "expired":
                return "expired"
        if a.get("valid_until_ts") and now > a["valid_until_ts"]:
            return "expired"
        return "fresh"

    def _save_status(self):
        tmp = self.status_file + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.status, fh)
        os.replace(tmp, self.status_file)


# ---------------- would-be trades (15 Dec 2026): alert_outcomes.csv ----------------
OUTCOME_COLS = ["id", "time", "bot", "strategy", "symbol", "side", "entry", "entry_fill", "stop", "target", "qty",
                "status", "exit_time", "exit_price", "exit_reason", "r", "pnl", "charges", "mfe_r", "mae_r", "mark_r",
                "mark_price", "checked_to", "updated"]
FINAL = ("target", "stop", "breakeven", "trail", "time")


def _ts(x):
    return x.timestamp() if hasattr(x, "timestamp") else float(x)


def simulate(side, entry, stop, target, qty, candles, end_ts, cost, slip_entry=0.0, slip_stop=0.0, slip_other=0.0,
             trail_start_r=3, trail_gap_r=1, be_r=1.0):
    """The would-be trade of an alert, on 1-minute candles that START after the alert's minute
    (candles: [{"t": start epoch s, "o", "h", "l", "c"}], sorted). Paper-book rules: stop; breakeven at be_r;
    with a target: exit there (2R); without one: trail from trail_start_r in whole R, trail_gap_r behind. A candle that
    touches both the stop and the target: stop first. A candle opening beyond the stop / target fills at its open.
    end_ts: forced exit at the open of the first candle starting at or after it ("time"; NSE 15:15, crypto +24 h).
    Levels move only after a candle closes (a breakeven / trail reached inside a candle protects from the next one).
    cost(side, entry_fill, exit_px, qty) -> charges. slip_*: shares of the price (entry; stop / breakeven / trail
    exits; target / time exits), always against the trade. R = net P&L / (|entry - stop| x qty).
    Returns a dict: status ("live" or a FINAL reason), exit_ts, exit_price, r, pnl, charges, mfe_r, mae_r, mark_r,
    mark_price, checked_to (start of the last candle used)."""
    sg = 1 if side == "LONG" else -1
    r0 = abs(entry - stop)
    if not r0 or not qty:
        return None
    fill = entry * (1 + sg * slip_entry)
    st, be, trail_n = stop, False, 0
    mfe = mae = 0.0
    out = {"status": "live", "exit_ts": None, "exit_price": None, "checked_to": None}

    def close(px, why, t, slip):
        px = px * (1 - sg * slip)
        ch = cost(side, fill, px, qty)
        net = (px - fill) * sg * qty - ch
        out.update(status=why, exit_ts=t, exit_price=round(px, 8), charges=round(ch, 4), pnl=round(net, 4),
                   r=round(net / (r0 * qty), 3))

    last = None
    for c in candles:
        if c["t"] >= end_ts:
            close(c["o"], "time", c["t"], slip_other)
            break
        lo, hi = (c["l"], c["h"]) if sg > 0 else (c["h"], c["l"])          # adverse, favourable
        mfe = max(mfe, (hi - entry) * sg / r0)
        mae = min(mae, (lo - entry) * sg / r0)
        out["checked_to"] = c["t"]
        last = c
        if (lo - st) * sg <= 0:                                            # stop touched (stop first)
            px = c["o"] if (c["o"] - st) * sg < 0 else st
            close(px, "trail" if trail_n else "breakeven" if be else "stop", c["t"] + 60, slip_stop)
            break
        if target is not None and (hi - target) * sg >= 0:
            px = c["o"] if (c["o"] - target) * sg > 0 else target
            close(px, "target", c["t"] + 60, slip_other)
            break
        if not be and mfe >= be_r:
            st, be = entry, True
        if target is None and mfe >= trail_start_r:
            n = int(math.floor(mfe + 1e-9))
            new = entry + sg * (n - trail_gap_r) * r0
            if (new - st) * sg > 0:
                st, trail_n = new, n
    out.update(mfe_r=round(mfe, 3), mae_r=round(mae, 3))
    if out["status"] == "live":
        px = last["c"] if last else entry
        ch = cost(side, fill, px, qty)
        net = (px - fill) * sg * qty - ch
        out.update(mark_price=px, mark_r=round(net / (r0 * qty), 3), pnl=round(net, 4), charges=round(ch, 4))
    return out


class Outcomes:
    """alert_outcomes.csv: one row per alert (its would-be trade), rewritten atomically on change.
    qty_of(alert) -> the suggested size in units; end_of(alert) -> forced-exit epoch; cost(side, entry, exit, qty,
    symbol) -> charges; slips: see simulate."""

    def __init__(self, data_dir, cost, qty_of, end_of, slips=(0.0, 0.0, 0.0)):
        self.path = os.path.join(str(data_dir), "alert_outcomes.csv")
        self.cost, self.qty_of, self.end_of, self.slips = cost, qty_of, end_of, slips
        self.rows = {}
        try:
            with open(self.path, newline="") as fh:
                for r in csv.DictReader(fh):
                    self.rows[r["id"]] = r
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            log.warning("alert_outcomes.csv load: %s", e)

    def due(self, alerts):
        """Alerts (Alerts.live values) whose would-be trade is not finished."""
        return [a for a in alerts if (self.rows.get(a["id"]) or {}).get("status") not in FINAL]

    def update(self, a, candles, now=None):
        """candles: 1-minute candles of a's symbol ({"t","o","h","l","c"}); the ones starting after the alert's
        minute are used. Returns the row (None if the alert has no usable levels)."""
        try:
            now = now or time.time()
            start = int(a["time_ts"]) // 60 * 60 + 60
            cs = [c for c in candles if c["t"] >= start]
            qty = self.qty_of(a)
            end = self.end_of(a)
            cost = lambda side, e, x, q: self.cost(side, e, x, q, a["symbol"])  # noqa: E731
            res = simulate(a["side"], a["entry"], a["stop"], a.get("target"), qty, cs, end, cost, *self.slips)
            if res is None:
                return None
            if res["status"] == "live" and now >= end + 120 and not cs:
                return None                                   # no candles at all: leave it (data missing)
            iso = lambda t: datetime.fromtimestamp(t, IST).isoformat(timespec="seconds") if t else ""  # noqa: E731
            sg = 1 if a["side"] == "LONG" else -1
            row = {"id": a["id"], "time": iso(a["time_ts"]), "bot": a.get("bot", ""), "strategy": a["strategy"],
                   "symbol": a["symbol"], "side": a["side"], "entry": a["entry"],
                   "entry_fill": round(a["entry"] * (1 + sg * self.slips[0]), 8), "stop": a["stop"],
                   "target": "" if a.get("target") is None else a["target"], "qty": qty, "status": res["status"],
                   "exit_time": iso(res.get("exit_ts")), "exit_price": res.get("exit_price") or "",
                   "exit_reason": {"target": "2R target", "stop": "stop", "breakeven": "breakeven stop",
                                   "trail": "trailing stop", "time": "time exit (15:15 / 24 h)"}.get(res["status"], ""),
                   "r": "" if res["status"] == "live" else res.get("r", ""), "pnl": res.get("pnl", ""),
                   "charges": res.get("charges", ""), "mfe_r": res.get("mfe_r", ""), "mae_r": res.get("mae_r", ""),
                   "mark_r": res.get("mark_r", "") if res["status"] == "live" else "",
                   "mark_price": res.get("mark_price", "") if res["status"] == "live" else "",
                   "checked_to": iso(res.get("checked_to")), "updated": iso(now)}
            self.rows[a["id"]] = row
            return row
        except Exception as e:  # noqa: BLE001
            log.warning("alert outcome %s: %s", a.get("id"), e)
            return None

    def mark(self, prices, now=None):
        """Mark-to-market of the live would-be trades from last prices (between candle passes)."""
        now = now or time.time()
        for r in self.rows.values():
            px = prices.get(r["symbol"]) if r.get("status") == "live" else None
            if not px:
                continue
            try:
                e, s, q = float(r["entry_fill"]), float(r["stop"]), float(r["qty"])
                sg = 1 if r["side"] == "LONG" else -1
                net = (px - e) * sg * q - self.cost(r["side"], e, px, q, r["symbol"])
                r.update(mark_price=px, mark_r=round(net / (abs(float(r["entry"]) - s) * q), 3), pnl=round(net, 4),
                         updated=datetime.fromtimestamp(now, IST).isoformat(timespec="seconds"))
            except (TypeError, ValueError, ZeroDivisionError):
                continue

    def save(self):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=OUTCOME_COLS, extrasaction="ignore")
                w.writeheader()
                for r in sorted(self.rows.values(), key=lambda r: r.get("time") or ""):
                    w.writerow(r)
            os.replace(tmp, self.path)
        except Exception as e:  # noqa: BLE001
            log.warning("alert_outcomes.csv save: %s", e)

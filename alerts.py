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
Settings: a small JSON file shared by both bots, {"nse": true, "crypto": true}; /alerts on|off (both) and
/alerts nse|crypto on|off. Missing file = both on.
"""
import csv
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
              "detail"]
KEEP_S = 48 * 3600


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
    def __init__(self, send, data_dir, bot, settings_path, tg_max=8, short=None, site="mintoro.app"):
        self.send, self.bot, self.settings_path = send, bot, str(settings_path)
        self.short = short or (lambda s: s)
        self.csv = os.path.join(str(data_dir), "alerts.csv")
        self.status_file = os.path.join(str(data_dir), "alerts_status.json")
        self.tg_max, self.site = tg_max, site
        self.queue, self.q_minute, self.q_last = [], None, 0.0
        self.lock = threading.Lock()
        self.live = {}          # id -> alert row (floats) for the last KEEP_S
        self.status = {}        # id -> {"status", "updated", "hi", "lo", "hit_at"}
        self._load()

    # ---------- state ----------
    def _load(self):
        try:
            self.status = json.loads(open(self.status_file).read())
        except Exception:  # noqa: BLE001
            self.status = {}
        try:
            cut = time.time() - KEEP_S
            with open(self.csv, newline="") as fh:
                for r in csv.DictReader(fh):
                    t = datetime.fromisoformat(r["time"]).timestamp()
                    if t >= cut:
                        self.live[r["id"]] = self._parse(r)
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            log.warning("alerts.csv load: %s", e)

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
                new = not os.path.exists(self.csv)
                with open(self.csv, "a", newline="") as fh:
                    w = csv.DictWriter(fh, fieldnames=ALERT_COLS, extrasaction="ignore")
                    if new:
                        w.writeheader()
                    w.writerow(row)
                p = self._parse({k: str(v) for k, v in row.items()})
                self.live[a["id"]] = p
                self.status[a["id"]] = {"status": "fresh", "updated": row["time"], "hi": p["entry"], "lo": p["entry"],
                                        "hit_at": None}
                self._save_status()
                if self.enabled():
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

    # ---------- Telegram ----------
    def flush(self, force=False):
        """Send what is queued once its minute is over (or 4 s after the last alert). Call often."""
        try:
            with self.lock:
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

    def text_one(self, a):
        t = datetime.fromtimestamp(a["time_ts"], IST).strftime("%H:%M:%S")
        return (f"🔔 ALERT {a['strategy']} · {'🟢 LONG' if a['side'] == 'LONG' else '🔴 SHORT'} {self.short(a['symbol'])}\n"
                f"{t} IST · {self._levels(a)}\n"
                f"Size: {a['size_note']}\n{self._until(a)}")

    def text_group(self, q):
        t = datetime.fromtimestamp(q[0]["time_ts"], IST).strftime("%H:%M")
        lines = [f"🔔 {len(q)} ALERTS {t} IST"]
        for a in q[:self.tg_max]:
            lines.append(f"\n{a['strategy']} · {'🟢 LONG' if a['side'] == 'LONG' else '🔴 SHORT'} {self.short(a['symbol'])}\n"
                         f"{self._levels(a)}\nSize: {a['size_note']} · {self._until(a)}")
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

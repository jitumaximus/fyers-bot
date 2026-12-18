"""Four NSE paper books (16 Dec 2026). PAPER ONLY: no order is ever sent; fills are simulated on the live depth
(entries and exits walk the 5 levels on our side; what they can't hold is priced at the last level).
Rs 2,50,000 each (config.NB_CAPITAL), own balances; Telegram on entry / exit; one trades.csv row per closed trade (the
book name in "strategy", the same columns as the other books); every signal also goes to the alerts (alerts.csv,
would-be tracking, Alerts page), whether the book takes it or not.

BIG GAP SHORT (stock futures; scripts/stock_gapdown_short.py)
  09:20:00: gap = the future's 09:15 open / its previous close - 1 (one batched quote: open_price, prev_close_price);
  relative = gap - the median gap of all F&O stock futures. relative <= -8% -> SHORT the future, at most 2 a day (most
  negative first), lots = what the book's margin allows (Fyers margin API), the balance split equally between them.
  Stop +2% above the fill (on the future's LTP); exit at the stop or 15:15. Never overnight.
SNAP-BACK 3% (cash intraday MIS, NSE:<SYM>-EQ; scripts/stock_snapback_spot.py)
  Every 5m candle close from 09:40 to 14:10: 15-min return = close / close 3 candles ago - 1, minus the median of all
  F&O stocks. The "close" is the batched LTP snapshot taken 1-3 s after the candle ends (one quote call per 50 stocks,
  no per-stock candle calls). |relative| >= 3% -> at the NEXT 5m close trade against it (buy a drop, short a spike).
  Position value = 2.5x the book balance (16 Dec 2026; was 1x), at most 2 open (largest |relative| first, the rest
  skipped), one per stock; all open positions together never above 5x the balance (MIS 5x). Each entry's MIS margin
  comes from the Fyers margin API; if the book's free margin (balance - margin of the open positions) can't cover it,
  the quantity is sized down to what it covers.
  Stop 1% from the fill (LTP); exit at the stop, 60 min after entry, or 15:15.
  Trail (18 Dec 2026): 15m candles of the cash listing (09:15 grid), read 3 s after each close from Fyers history;
  only candles that start after the entry count. LONG: a green candle (close > open) -> stop = max(stop, its low);
  SHORT: a red candle (close < open) -> stop = min(stop, its high). Never loosens. A candle still missing 60 s after
  its close: stop kept, logged. A trailed stop that is hit exits as "TRAIL STOP" (the first 1% stop: "STOP").
BULL FLAG MIDLINE / BEAR FLAG MIDLINE (stock futures, 1 lot; since 16 Dec 2026 the 15m CHANNEL rule, flagchannel.py;
  trading-lab scripts/stock_flag_channel.py)
  Today's 15m candles of the future (09:15-based; pole and flag in the same session). Pole: >= 2% in 1-12 candles.
  Flag: 4-16 candles after the pole's top inside 50% of the pole, fitted with a parallel channel (least-squares line
  through the candle midpoints, shifted to the highest high / lowest low), sloping down or flat (bull) / up or flat
  (bear). Midline = halfway between the lines. READY after >= 2 separate touch-and-bounces of the midline (tolerance
  10% of the channel width). Dead on a close beyond the channel (by more than the tolerance), past the top or the 50%
  level, or after 16 flag candles. Found at the hourly refresh (one 15m history call per future, 10:15 ... 15:15);
  then rechecked from 1m candles at every 14th-minute check.
  Entry at the 14th minute of a 15m candle (09:29, 09:44, ...; before 15:00): flag READY, this candle opened above
  midline - tol, its low so far <= midline + tol and the LTP is between the midline and the upper line (projected to
  this candle) -> BUY (bear mirrored -> SHORT). Stop (16 Dec 2026, was the entry candle's low): the channel's lower
  line (bull) / upper line (bear) projected to the entry candle, - / + 1 tick, at most 2%, at least 0.15% away.
  Trail: a 5m close beyond the channel's upper line (bull) / lower line (bear), projected to that candle, moves the stop
  to the entry fill; after that, each completed 1H candle's low (bull) / high (bear) if better. Exit: stop, or 15:15 of the next trading day. At most 3
  open per book (margin permitting), one per stock.
State: data/nsebooks_state.json (balances, open positions, today's signals and flag setups; read by mintoro-api)."""
import csv
import json
import logging
import math
import os
import statistics
import time
from datetime import datetime, timedelta

import config
import flagchannel as FC
import straddle
import trader as T
from fyers_client import AuthError, now_ist

log = logging.getLogger("nsebooks")
GAP, SNAP, BULL, BEAR = "BIG GAP SHORT", "SNAP-BACK 3%", "BULL FLAG MIDLINE", "BEAR FLAG MIDLINE"
BOOKS = (GAP, SNAP, BULL, BEAR)
ABBR = {GAP: "BGS", SNAP: "SB3", BULL: "BFM", BEAR: "BRM"}
FLAG_BOOK = {"LONG": BULL, "SHORT": BEAR}


def _state():
    return config.DATA_DIR / "nsebooks_state.json"


# ---------------- pure helpers (tested) ----------------
def trading_day(d):
    return straddle.trading_day(d)


def next_trading_day(d):
    d += timedelta(days=1)
    while not trading_day(d):
        d += timedelta(days=1)
    return d


def at(now, hhmm):
    return now.replace(hour=hhmm.hour, minute=hhmm.minute, second=hhmm.second, microsecond=0)


def tick_round(px, tick, mode):
    return T._tick_round(px, tick or 0.05, mode)


def relative(values, min_n=1):
    """{sym: x} -> ({sym: x - median}, median); ({}, None) with fewer than min_n values."""
    v = {s: x for s, x in values.items() if x is not None and math.isfinite(x)}
    if len(v) < max(1, min_n):
        return {}, None
    med = statistics.median(v.values())
    return {s: x - med for s, x in v.items()}, med


def gap_signals(quotes, thr=None, min_n=50):
    """quotes {future: {"open_price", "prev_close_price", "lp"}} -> (signals [(sym, rel, gap)] most negative first
    with rel <= thr, median gap, n)."""
    thr = config.GAP_REL if thr is None else thr
    gaps = {}
    for s, v in quotes.items():
        o, pc = float(v.get("open_price") or 0), float(v.get("prev_close_price") or 0)
        if o > 0 and pc > 0:
            gaps[s] = o / pc - 1
    rel, med = relative(gaps, min_n)
    sig = sorted(((s, r, gaps[s]) for s, r in rel.items() if r <= thr), key=lambda x: x[1])
    return sig, med, len(gaps)


def snap_signals(now_px, prev_px, thr=None, min_n=None):
    """15-min return per stock (now / 3 candles ago - 1) minus the median -> [(sym, rel, ret)] with |rel| >= thr,
    largest |rel| first; plus the median and n."""
    thr = config.SNAP_REL if thr is None else thr
    min_n = config.SNAP_MIN_STOCKS if min_n is None else min_n
    ret = {s: p / prev_px[s] - 1 for s, p in now_px.items() if p and prev_px.get(s)}
    rel, med = relative(ret, min_n)
    sig = sorted(((s, r, ret[s]) for s, r in rel.items() if abs(r) >= thr), key=lambda x: -abs(x[1]))
    return sig, med, len(ret)


def bar_end(ts):
    """End of the hourly candle starting at ts (the 15:15 candle ends at 15:30)."""
    return ts + timedelta(minutes=15 if (ts.hour, ts.minute) == (15, 15) else 60)


def is_check_minute(now):
    """The 14th minute of a 09:15-based 15m candle (09:29, 09:44, 09:59, ...)."""
    return (now.hour * 60 + now.minute - 555) % 15 == 14


def candle15_start(now):
    m = (now.hour * 60 + now.minute - 555) % 15
    return (now - timedelta(minutes=m)).replace(second=0, microsecond=0)


def candles15(rows, now):
    """Today's 1m or 15m rows [{"ts","open","high","low","close"}] -> (completed 15m candles, the forming one or None),
    09:15-based. A candle is completed when it ends at or before now."""
    out = {}
    for r in sorted(rows, key=lambda r: r["ts"]):
        if r["ts"] > now:
            continue
        st = candle15_start(r["ts"])
        c = out.get(st)
        if c is None:
            out[st] = {"ts": st, "open": r["open"], "high": r["high"], "low": r["low"], "close": r["close"]}
        else:
            c.update(high=max(c["high"], r["high"]), low=min(c["low"], r["low"]), close=r["close"])
    done = [out[k] for k in sorted(out) if k + timedelta(minutes=15) <= now]
    cur = out.get(candle15_start(now))
    return done, cur


def to_hourly(c15):
    """Completed 15m candles -> 09:15-based hourly candles (only the hours whose 15m candles are all there or the
    15:15 one)."""
    out = {}
    for c in c15:
        m = (c["ts"].hour * 60 + c["ts"].minute - 555) % 60
        st = c["ts"] - timedelta(minutes=m)
        h = out.setdefault(st, {"ts": st, "open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"],
                                "n": 0})
        h.update(high=max(h["high"], c["high"]), low=min(h["low"], c["low"]), close=c["close"], n=h["n"] + 1)
    return [out[k] for k in sorted(out) if out[k]["n"] == 4 or (k.hour, k.minute) == (15, 15)]


def chan_x(flag_start, ts):
    """Channel x of the 15m candle holding ts (x = 0 is the flag's first candle; a later day counts from the flag
    day's last candle, 15:15)."""
    fs = datetime.fromisoformat(flag_start) if isinstance(flag_start, str) else flag_start
    t = candle15_start(ts)
    if t.date() != fs.date():
        t = fs.replace(hour=15, minute=15)
    return int(round((t - fs).total_seconds() / 900))


def setup_record(s, done):
    """flagchannel.find() result on the completed 15m candles `done` -> the stored setup fields. flag_high / flag_low /
    mid are the channel lines projected to the next candle (before the channel exists: the flag's range so far)."""
    pe = done[s["pole_end"]]["ts"]
    fs = pe + timedelta(minutes=15)
    flag = done[s["pole_end"] + 1:]
    nx = s.get("next")
    if nx:
        hi, lo, mid = nx["upper"], nx["lower"], nx["mid"]
    elif flag:
        hi, lo = max(c["high"] for c in flag), min(c["low"] for c in flag)
        mid = (hi + lo) / 2
    else:
        hi = lo = mid = s["top"]
    r2 = lambda v: round(v, 2)  # noqa: E731
    return {"side": s["side"], "pole_start": done[s["pole_start"]]["ts"].isoformat(), "pole_end": pe.isoformat(),
            "pole_pct": s["pole_pct"], "top": s["top"], "inval": r2(s["inval"]), "flag_start": fs.isoformat(),
            "flag_n": s["flag_n"], "touches": s["touches"], "chan_status": s["status"], "chan_reason": s["reason"],
            "slope": r2(s["slope"]) if s.get("slope") is not None else None,
            "channel": {k: round(v, 6) for k, v in s["channel"].items()} if s.get("channel") else None,
            "tol": round(s["tol"], 4) if s.get("tol") is not None else None,
            "flag_high": r2(hi), "flag_low": r2(lo), "mid": r2(mid),
            "start": fs.isoformat(), "end": (fs + timedelta(minutes=15 * (FC.MAX_FLAG + 1))).isoformat()}


def flag_stop(side, entry, candle_low, candle_high, tick):
    """Candle low - 1 tick (long) / high + 1 tick (short), at most FLAG_MAX_STOP, at least FLAG_MIN_STOP away."""
    if side == "LONG":
        stop = candle_low - tick
        stop = max(stop, entry * (1 - config.FLAG_MAX_STOP))
        stop = min(stop, entry * (1 - config.FLAG_MIN_STOP))
        return tick_round(stop, tick, "down")
    stop = candle_high + tick
    stop = min(stop, entry * (1 + config.FLAG_MAX_STOP))
    stop = max(stop, entry * (1 + config.FLAG_MIN_STOP))
    return tick_round(stop, tick, "up")


def walk_fill(levels, qty, fallback):
    """Average fill of qty walking [(price, qty)] best first; what they can't hold at the last level. (fill, note)."""
    if not levels:
        return fallback, "no depth: LTP"
    left, cost = qty, 0.0
    for px, q in levels:
        take = min(left, q)
        cost += take * px
        left -= take
        if left <= 0:
            break
    note = "depth"
    if left > 0:
        cost += left * levels[-1][0]
        note = f"5 levels hold {qty - left:g} of {qty:g}, rest at the last level"
    return round(cost / qty, 4), note


def book_charges(book, side, entry, exit_, qty):
    return (T.equity_charges if book == SNAP else T.charges)(side, entry, exit_, qty)


# ---------------- the books ----------------
class Books:
    def __init__(self, bot):
        self.b = bot
        self.st = self._load()
        self.snaps = {}                 # 5m boundary -> {spot symbol: LTP snapshot}
        self.snap_pending = []          # signals waiting for the next 5m close
        self.last_snap = self.last_flag_check = self.last_trail5 = self.last_hour = None
        self.flag_queue, self.flag_queue_for = [], None
        self.flag_found, self.flag_t0 = 0, time.time()
        self.last_check = 0.0
        self.in_tick = False
        self.trail_try = {}             # (spot, candle start) -> last history call (SNAP-BACK trail)

    # ---------- state ----------
    def _load(self):
        try:
            st = json.loads(_state().read_text())
        except Exception:  # noqa: BLE001
            st = {}
        st.setdefault("since", now_ist().isoformat(timespec="seconds"))
        st.setdefault("books", {})
        for b in BOOKS:
            bk = st["books"].setdefault(b, {})
            bk.setdefault("balance", config.NB_CAPITAL)
            bk.setdefault("start", config.NB_CAPITAL)
            bk.setdefault("since", st["since"])
            bk.setdefault("trades", 0)
            bk.setdefault("wins", 0)
            bk.setdefault("positions", [])
        st.setdefault("day", None)
        st.setdefault("gap", {})
        st.setdefault("snap", {})
        st.setdefault("setups", [])
        return st

    def save(self):
        tmp = _state().with_name(_state().name + ".tmp")
        tmp.write_text(json.dumps(self.st, indent=1, default=str))
        os.replace(tmp, _state())

    def book(self, name):
        return self.st["books"][name]

    def positions(self, name=None):
        return [(b, p) for b in BOOKS if name in (None, b) for p in self.book(b)["positions"]]

    def cash(self, name):
        bk = self.book(name)
        return bk["balance"] - sum(p.get("margin") or 0 for p in bk["positions"])

    def notify(self, text):
        try:
            self.b.tg.send(text)
        except Exception as e:  # noqa: BLE001
            log.warning("telegram: %s", e)

    def new_day(self, today):
        if self.st["day"] == str(today):
            return
        self.st["day"] = str(today)
        self.st["gap"] = {"date": str(today), "status": "waiting"}
        self.st["snap"] = {"date": str(today), "signals": [], "last": None}
        keep = [s for s in self.st["setups"] if s.get("status") == "watching"
                and datetime.fromisoformat(s["end"]).date() >= today]
        self.st["setups"] = keep
        self.snaps, self.snap_pending = {}, []
        self.save()

    def fno(self):
        """{future: universe info} of the F&O stock futures (the bot's universe)."""
        return self.b.universe or {}

    # ---------- loop entry points ----------
    def tick(self, now=None):
        """From Bot.tick (every loop and during long scans): stops / time exits every NB_CHECK_S, the 09:20 gap
        check and the 5m snapshots (time-critical). Never raises except AuthError."""
        if self.in_tick:
            return
        self.in_tick = True
        try:
            now = now or now_ist()
            if not trading_day(now.date()) or not self.fno():
                return
            self.new_day(now.date())
            t = now.time()
            if config.MARKET_OPEN <= t <= config.MARKET_CLOSE:
                self.monitor(now)
                self.snap_trail15(now)
            if config.GAP_TIME <= t and self.st["gap"].get("status") == "waiting":
                self.gap_check(now)
            self.snap_step(now)
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("nsebooks tick: %s", e)
        finally:
            self.in_tick = False

    def step(self, now):
        """From Bot.step while the market is live: flag refresh (chunked), 14th-minute entries, trail checks."""
        try:
            if not trading_day(now.date()) or not self.fno():
                return
            self.new_day(now.date())
            self.flag_hourly(now)
            self.flag_entries(now)
            self.flag_trail5(now)
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("nsebooks step: %s", e)

    # ---------- BIG GAP SHORT ----------
    def gap_check(self, now):
        g = self.st["gap"]
        if now.time() > config.GAP_LATEST:
            g.update(status="skipped", reason=f"first reached at {now:%H:%M:%S}, after {config.GAP_LATEST:%H:%M}")
            self.save()
            return
        futs = list(self.fno())
        q = self.b.client.quotes(futs)
        sig, med, n = gap_signals(q)
        g.update(status="checked", time=now.strftime("%H:%M:%S"), stocks=n,
                 median_pct=round(med * 100, 3) if med is not None else None,
                 signals=[{"symbol": s, "rel_pct": round(r * 100, 2), "gap_pct": round(gp * 100, 2),
                           "ltp": float((q.get(s) or {}).get("lp") or 0)} for s, r, gp in sig])
        log.info("BIG GAP SHORT %s: %d futures, median gap %s%%, %d signal(s)", now.date(), n,
                 g["median_pct"], len(sig))
        take = sig[:config.GAP_MAX]
        bal = self.book(GAP)["balance"]
        budget = bal / len(take) if take else 0
        for i, (s, r, gp) in enumerate(sig):
            info = self.fno()[s]
            v = q.get(s) or {}
            res = self.gap_enter(now, s, info, r, gp, v, budget) if i < len(take) else \
                {"taken": False, "reason": f"max {config.GAP_MAX} a day"}
            g["signals"][i].update(taken=res["taken"], reason=res.get("reason", ""))
            self.alert(now, GAP, s, "SHORT", res.get("entry") or float(v.get("lp") or 0), res.get("stop"), res,
                       info, at(now, config.NB_CLOSE),
                       f"Gap {gp * 100:+.1f}% vs median {g['median_pct']:+.2f}% = relative {r * 100:+.1f}% "
                       f"(<= {config.GAP_REL * 100:.0f}%); stop +{config.GAP_STOP * 100:.0f}%, exit 15:15")
        if not sig:
            g["reason"] = "no future gapped down 8% below the median"
        self.save()

    def gap_enter(self, now, fut, info, rel, gap, quote, budget):
        lot = info["lot"]
        try:
            per_lot = self.b.client.margin(fut, lot, "SHORT")
            lots = int(budget // per_lot) if per_lot > 0 else 0
            margin = per_lot
            while lots > 1:
                margin = self.b.client.margin(fut, lot * lots, "SHORT")
                if margin <= budget:
                    break
                lots -= 1
            if lots == 1:
                margin = per_lot
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            return {"taken": False, "reason": f"margin lookup failed: {str(e)[:60]}"}
        if lots < 1:
            return {"taken": False, "reason": f"1 lot needs Rs {per_lot:,.0f} > Rs {budget:,.0f}", "lots": 0,
                    "per_lot": per_lot}
        setup = (f"gap {gap * 100:+.2f}% (open {quote.get('open_price')} / prev close {quote.get('prev_close_price')}), "
                 f"relative {rel * 100:+.2f}% | {lots} lot(s), margin Rs {margin:,.0f} of Rs {budget:,.0f}")
        p = self.open(GAP, fut, fut, "SHORT", lots * lot, lot, info["fut_tick"], margin, setup,
                      stop_pct=config.GAP_STOP, exit_by=at(now, config.NB_CLOSE), ltp=float(quote.get("lp") or 0))
        if not p:
            return {"taken": False, "reason": "no price / depth"}
        return {"taken": True, "entry": p["fut_entry"], "stop": p["stop"], "lots": lots, "qty": p["qty"],
                "per_lot": per_lot}

    # ---------- SNAP-BACK 3% ----------
    def snap_step(self, now):
        b5 = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
        if b5 == self.last_snap or now < b5 + timedelta(seconds=1):
            return
        t = b5.time()
        if not (config.SNAP_SNAPSHOT_FROM <= t <= config.SNAP_ENTRY_TO):
            return
        if now > b5 + timedelta(seconds=40):            # too late for this close (bot busy / restarted): next one
            self.last_snap = b5
            return
        self.last_snap = b5
        spots = {u["spot"]: u for u in self.fno().values() if u.get("spot")}
        px = self.b.client.ltp(list(spots))
        self.snaps[b5] = px
        for k in [k for k in self.snaps if k < b5 - timedelta(minutes=30)]:
            del self.snaps[k]
        s = self.st["snap"]
        s["last"] = b5.strftime("%H:%M")
        # 1) last close's signals: enter now (the next 5m close), largest |relative| first
        pend, self.snap_pending = self.snap_pending, []
        for sg in pend:
            self.snap_enter(now, sg, px.get(sg["symbol"]), spots.get(sg["symbol"]))
        # 2) this close's signals
        if config.SNAP_FROM <= t <= config.SNAP_TO:
            prev = self.snaps.get(b5 - timedelta(minutes=15))
            if not prev:
                log.info("SNAP-BACK %s: no snapshot of %s (bot started later): no check",
                         b5.strftime("%H:%M"), (b5 - timedelta(minutes=15)).strftime("%H:%M"))
            else:
                sig, med, n = snap_signals(px, prev)
                s["last_check"] = {"time": b5.strftime("%H:%M"), "stocks": n,
                                   "median_pct": round(med * 100, 3) if med is not None else None,
                                   "signals": len(sig)}
                for sym, r, ret in sig:
                    side = "LONG" if r < 0 else "SHORT"
                    row = {"time": b5.strftime("%H:%M"), "symbol": sym, "side": side, "rel_pct": round(r * 100, 2),
                           "ret_pct": round(ret * 100, 2), "signal_price": px.get(sym)}
                    s["signals"].append(row)
                    self.snap_pending.append(row)
                    self.alert(now, SNAP, sym, side, px.get(sym), None, {"taken": None}, spots.get(sym),
                               min(b5 + timedelta(minutes=5 + config.SNAP_HOLD_MIN), at(now, config.NB_CLOSE)),
                               f"15-min move {ret * 100:+.2f}% vs median {med * 100:+.2f}% = relative {r * 100:+.2f}%: "
                               f"{'buy the drop' if side == 'LONG' else 'short the spike'} at the {b5 + timedelta(minutes=5):%H:%M} "
                               f"close, stop {config.SNAP_STOP * 100:.0f}%, exit after {config.SNAP_HOLD_MIN} min")
                if sig:
                    log.info("SNAP-BACK %s: %d signal(s): %s", b5.strftime("%H:%M"), len(sig),
                             ", ".join(f"{x[0]} {x[1] * 100:+.1f}%" for x in sig[:5]))
        s["signals"] = s["signals"][-60:]
        self.save()

    def snap_enter(self, now, sg, ltp, info):
        sym, side = sg["symbol"], sg["side"]
        bk = self.book(SNAP)
        reason = None
        if len(bk["positions"]) >= config.SNAP_MAX_OPEN:
            reason = f"{config.SNAP_MAX_OPEN} positions open"
        elif any(p["spot"] == sym for p in bk["positions"]):
            reason = "already in this stock"
        elif not ltp or not info:
            reason = "no price"
        qty, margin, mnote = (self.snap_size(sym, side, ltp) if not reason else (0, 0.0, ""))
        if not reason and qty < 1:
            reason = f"no margin for 1 share ({mnote})"
        if reason:
            sg.update(taken=False, reason=reason)
            log.info("SNAP-BACK %s %s skipped: %s", sym, side, reason)
            return
        setup = (f"{sg['time']} close: 15-min move {sg['ret_pct']:+.2f}%, relative {sg['rel_pct']:+.2f}% -> "
                 f"{'buy the drop' if side == 'LONG' else 'short the spike'} | position {qty} shares ≈ "
                 f"Rs {qty * ltp:,.0f} ({qty * ltp / bk['balance']:.2f}x the book), MIS margin Rs {margin:,.0f} ({mnote})")
        exit_by = min(now + timedelta(minutes=config.SNAP_HOLD_MIN), at(now, config.NB_CLOSE))
        p = self.open(SNAP, sym, sym, side, qty, 1, info.get("spot_tick") or 0.05, margin,
                      setup, stop_pct=config.SNAP_STOP, exit_by=exit_by, ltp=ltp,
                      extra={"trail_rule": "15m", "trail_last": None} if config.SNAP_TRAIL else None)
        sg.update(taken=bool(p), reason="" if p else "no depth", entry=p and p["fut_entry"])

    def snap_trail15(self, now):
        """18 Dec 2026: the SNAP-BACK 3% 15m candle trail. SNAP_TRAIL_DELAY_S after each 15m close (09:15 grid), for each
        open position: every closed 15m candle of its cash listing that started after the entry and hasn't been used
        yet moves the stop (snap_trail_candle). The candle that just closed missing from the history: retried every
        SNAP_TRAIL_RETRY_S until SNAP_TRAIL_GIVEUP_S after the close, then the stop is kept and it is logged. The stop
        and the last candle used ("trail_last") are in the state file, so a restart keeps them."""
        pos = self.book(SNAP)["positions"]
        if not pos or not config.SNAP_TRAIL:
            return
        tf = timedelta(minutes=15)
        last = candle15_start(now) - tf                       # the newest closed 15m candle
        if now < last + tf + timedelta(seconds=config.SNAP_TRAIL_DELAY_S):
            return
        for p in list(pos):
            et = datetime.fromisoformat(p["entry_time"])
            done = datetime.fromisoformat(p["trail_last"]) if p.get("trail_last") else None
            if last <= et or (done is not None and last <= done):
                continue                                      # the entry candle (or older), or already used
            key = (p["spot"], last)
            if time.time() - self.trail_try.get(key, 0) < config.SNAP_TRAIL_RETRY_S:
                continue
            self.trail_try = {k: v for k, v in self.trail_try.items() if k[1] >= last - tf}
            self.trail_try[key] = time.time()
            try:
                rows = self.today_rows(p["spot"], 15, now)
            except AuthError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("SNAP-BACK trail %s: 15m history: %s", p["spot"], e)
                rows = []
            todo = [r for r in rows if et < r["ts"] <= last and (done is None or r["ts"] > done)]
            if not any(r["ts"] == last for r in todo):
                if now < last + tf + timedelta(seconds=config.SNAP_TRAIL_GIVEUP_S):
                    continue                                  # not there yet: next try in SNAP_TRAIL_RETRY_S
                log.warning("SNAP-BACK trail %s: the %s 15m candle is not available: stop %s kept",
                            p["spot"], last.strftime("%H:%M"), p["stop"])
            for r in todo:
                self.snap_trail_candle(p, r)
            p["trail_last"] = last.isoformat(timespec="seconds")
            self.save()

    def snap_trail_candle(self, p, c):
        """One closed 15m candle: LONG + green -> stop = max(stop, low); SHORT + red -> stop = min(stop, high)."""
        long_ = p["side"] == "LONG"
        if long_ and c["close"] > c["open"]:
            new = max(p["stop"], c["low"])
        elif not long_ and c["close"] < c["open"]:
            new = min(p["stop"], c["high"])
        else:
            return False
        if new == p["stop"]:
            return False
        old, p["stop"] = p["stop"], new
        p["trail_moves"] = (p.get("trail_moves") or 0) + 1
        log.info("SNAP-BACK trail %s %s: 15m %s candle %s: stop %s -> %s", p["spot"], p["side"],
                 c["ts"].strftime("%H:%M"), "low" if long_ else "high", old, new)
        self.notify(f"📈 {T.short_name(p['spot'])} [{SNAP}] stop {old} -> {new} (15m {c['ts']:%H:%M} "
                    f"{'green candle low' if long_ else 'red candle high'})")
        return True

    def snap_margin(self, sym, qty, side, ltp):
        """(MIS margin in Rs, source) for qty shares: the Fyers margin API, else the 20% MIS estimate."""
        try:
            return self.b.client.order_margin(sym, qty, side), "Fyers"
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("SNAP-BACK margin %s: %s (using %.0f%% of the value)", sym, e, config.SNAP_MIS_MARGIN * 100)
            return round(qty * ltp * config.SNAP_MIS_MARGIN, 2), f"Fyers margin lookup failed: {config.SNAP_MIS_MARGIN * 100:.0f}% estimate"

    def snap_size(self, sym, side, ltp):
        """(qty, margin, note): value = 2.5x the balance, capped so the open positions stay <= 5x the balance, then
        sized down until the MIS margin fits the book's free margin."""
        bk = self.book(SNAP)
        bal = bk["balance"]
        open_val = sum(p["qty"] * p["fut_entry"] for p in bk["positions"])
        value = max(0.0, min(config.SNAP_LEVERAGE * bal, config.SNAP_MAX_EXPOSURE * bal - open_val))
        qty = int(value // ltp)
        free = self.cash(SNAP)
        if qty < 1:
            return 0, 0.0, f"exposure cap {config.SNAP_MAX_EXPOSURE:g}x reached"
        margin, src = self.snap_margin(sym, qty, side, ltp)
        note = src
        for _ in range(4):
            if margin <= free or qty < 1:
                break
            qty = int(qty * free / margin * 0.995)
            note = f"{src}, sized down to the free margin Rs {free:,.0f}"
            if qty >= 1:
                margin, _ = self.snap_margin(sym, qty, side, ltp)
        if qty < 1 or margin > free:
            return 0, 0.0, f"{src}: needs Rs {margin:,.0f}, free Rs {free:,.0f}"
        return qty, round(margin, 2), note

    # ---------- FLAGS ----------
    def flag_hourly(self, now):
        """After each 1H candle closes (10:15, ..., 15:15, 15:30 + 20 s): every future's hourly candles, a few per
        loop (the bot keeps running between chunks): new flag setups; the open flag trades' hourly trail."""
        hour_end = None
        for h in config.FLAG_REFRESH_AT:
            x = at(now, h)
            if x + timedelta(seconds=20) <= now:
                hour_end = x
        if hour_end is None:
            return
        if self.flag_queue_for != hour_end:
            if self.flag_queue_for and self.flag_queue:
                log.info("FLAGS: %d futures not checked for %s (next hour started)", len(self.flag_queue),
                         self.flag_queue_for.strftime("%H:%M"))
            if now > hour_end + timedelta(minutes=40):          # bot started late in this hour: wait for the next
                self.flag_queue_for, self.flag_queue = hour_end, []
                return
            self.flag_queue_for = hour_end
            self.flag_queue = sorted(self.fno())
            self.flag_found = 0
            self.flag_t0 = time.time()
        if not self.flag_queue:
            return
        chunk, self.flag_queue = self.flag_queue[:config.FLAG_CHUNK], self.flag_queue[config.FLAG_CHUNK:]
        for fut in chunk:
            try:
                done, _ = candles15(self.today_rows(fut, 15, now), now)
            except AuthError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("flag 15m %s: %s", fut, e)
                continue
            self.flag_trail_hourly(fut, to_hourly(done))
            s = FC.find(done)
            if s and s["status"] in ("forming", "ready"):
                self.add_setup(now, fut, s, done)
        if not self.flag_queue:
            log.info("FLAGS %s: %d futures checked in %.0f s, %d new setup(s); %d watching", hour_end.strftime("%H:%M"),
                     len(self.fno()), time.time() - self.flag_t0, self.flag_found,
                     sum(x["status"] == "watching" for x in self.st["setups"]))
            self.save()

    def today_rows(self, fut, tf, now):
        """Today's candles of the future at tf minutes: [{"ts","open","high","low","close"}] (a repeated candle once)."""
        df = self.b.client.history(fut, tf, days=1)
        out = {}
        for r in df.itertuples():
            ts = r.ts.to_pydatetime()
            if ts.date() == now.date():
                out[ts] = {"ts": ts, "open": float(r.open), "high": float(r.high), "low": float(r.low),
                           "close": float(r.close)}
        return [out[k] for k in sorted(out)]

    def add_setup(self, now, fut, s, done):
        """Watch a 15m flag (forming or ready). One setup per pole: a pole already seen (in any status) is skipped; a
        newer pole replaces the one being watched."""
        book = FLAG_BOOK[s["side"]]
        rec = setup_record(s, done)
        for x in self.st["setups"]:
            if x["symbol"] != fut or x["book"] != book:
                continue
            if x.get("pole_end") == rec["pole_end"]:
                return
            if x["status"] == "watching":
                x.update(status="cancelled", reason="a newer pole replaced it")
        rec.update(symbol=fut, book=book, status="watching", found=now.isoformat(timespec="seconds"), reason="")
        self.st["setups"].append(rec)
        self.flag_found += 1
        log.info("%s setup %s: pole %+.2f%% (%s..%s), 15m flag %d candle(s), %s%s, channel %s / %s / %s, %d midline "
                 "touch(es)", book, fut, rec["pole_pct"], rec["pole_start"][11:16], rec["pole_end"][11:16],
                 rec["flag_n"], rec["chan_status"], f" ({rec['chan_reason']})" if rec["chan_reason"] else "",
                 rec["flag_high"], rec["mid"], rec["flag_low"], rec["touches"])

    def flag_entries(self, now):
        key = now.replace(second=0, microsecond=0)
        if not is_check_minute(now) or now.second < config.FLAG_CHECK_SECOND or key == self.last_flag_check:
            return
        self.last_flag_check = key
        live = []
        for s in self.st["setups"]:
            if s["status"] != "watching":
                continue
            if now >= datetime.fromisoformat(s["end"]):
                s.update(status="expired", reason="4-hour window over")
            elif now >= datetime.fromisoformat(s["start"]):
                live.append(s)
        if not live:
            self.save()
            return
        if now.time() >= config.FLAG_LAST_ENTRY:
            for s in live:
                s.update(status="expired", reason="no entries after 15:00")
            self.save()
            return
        px = self.b.client.ltp(sorted({s["symbol"] for s in live}))
        newer = []
        for s in live:
            fut, ltp = s["symbol"], px.get(s["symbol"])
            if "flag_start" not in s:                         # an hourly-rule setup from before 16 Dec 2026
                s.update(status="cancelled", reason="replaced by the 15m channel rule")
                continue
            if not ltp:
                continue
            try:
                done, cur = candles15(self.today_rows(fut, 1, now), now)
            except AuthError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("flag 1m %s: %s", fut, e)
                continue
            f = FC.find(done)
            same = f is not None and done[f["pole_end"]]["ts"].isoformat() == s["pole_end"] \
                and FLAG_BOOK[f["side"]] == s["book"]
            if not same:
                s.update(status="cancelled", reason="a newer pole replaced it" if f else "the pole / flag is gone")
                log.info("%s %s cancelled: %s", s["book"], fut, s["reason"])
                if f and f["status"] in ("forming", "ready"):
                    newer.append((fut, f, done))
                continue
            s.update({k: v for k, v in setup_record(f, done).items() if k not in ("start", "end")})
            if f["status"] == "dead":
                s.update(status="cancelled", reason=f["reason"])
                log.info("%s %s cancelled: %s", s["book"], fut, s["reason"])
                continue
            if cur is None:
                continue
            clo, chi = min(cur["low"], ltp), max(cur["high"], ltp)
            s["last_check"] = {"time": now.strftime("%H:%M:%S"), "ltp": ltp, "candle_low": clo, "candle_high": chi,
                               "chan_status": f["status"], "touches": f["touches"]}
            if FC.entry(f, cur["open"], clo, chi, ltp):
                self.flag_enter(now, s, ltp, {"candle_start": cur["ts"].strftime("%H:%M"), "candle_low": clo,
                                              "candle_high": chi, "ltp": ltp})
        for fut, f, done in newer:
            self.add_setup(now, fut, f, done)
        self.save()

    def flag_enter(self, now, s, ltp, info):
        book, side, fut = s["book"], s["side"], s["symbol"]
        u = self.fno().get(fut)
        if not u:
            s.update(status="cancelled", reason="not in today's universe")
            return
        tick, lot = u["fut_tick"], u["lot"]
        # stop beyond the channel: its lower line (bull) / upper line (bear) projected to this candle
        lo_ref, hi_ref = (s["flag_low"], s["flag_high"]) if s.get("channel") else (info["candle_low"], info["candle_high"])
        stop_ref = flag_stop(side, ltp, lo_ref, hi_ref, tick)
        bk = self.book(book)
        res = {"taken": False}
        reason = None
        if len(bk["positions"]) >= config.FLAG_MAX_OPEN:
            reason = f"{config.FLAG_MAX_OPEN} trades open"
        elif any(p["spot"] == fut for p in bk["positions"]):
            reason = "already in this future"
        margin = None
        if not reason:
            try:
                margin = self.b.client.margin(fut, lot, side)
            except AuthError:
                raise
            except Exception as e:  # noqa: BLE001
                reason = f"margin lookup failed: {str(e)[:60]}"
            if margin is not None and margin > self.cash(book):
                reason = f"1 lot needs Rs {margin:,.0f} > free cash Rs {self.cash(book):,.0f}"
        exit_by = at(datetime.combine(next_trading_day(now.date()), config.NB_CLOSE, now.tzinfo), config.NB_CLOSE)
        chan = (f"15m channel {s.get('flag_n')} candles, upper {s['flag_high']} / midline {s['mid']} / lower "
                f"{s['flag_low']}, {s.get('touches')} midline touches" if s.get("channel") else
                f"flag {s['flag_low']}-{s['flag_high']}, midline {s['mid']}")
        detail = (f"pole {s['pole_pct']:+.2f}%, {chan}; "
                  f"{info['candle_start']} 15m candle {'low' if side == 'LONG' else 'high'} so far "
                  f"{info['candle_low'] if side == 'LONG' else info['candle_high']}, LTP {ltp} "
                  f"{'above' if side == 'LONG' else 'below'} the midline")
        if reason:
            s.update(status="signal", reason=f"entry signal, not taken: {reason}")
            log.info("%s %s entry signal not taken: %s", book, fut, reason)
        else:
            p = self.open(book, fut, fut, side, lot, lot, tick, margin,
                          f"{detail} | 1 lot, margin Rs {margin:,.0f}", stop_fn=lambda e: flag_stop(
                              side, e, lo_ref, hi_ref, tick), exit_by=exit_by, ltp=ltp,
                          extra={"flag_high": s["flag_high"], "flag_low": s["flag_low"], "mid": s["mid"],
                                 "channel": s.get("channel"), "flag_start": s.get("flag_start"),
                                 "trail_armed": None})
            if p:
                s.update(status="entered", reason=f"entered {p['entry_time'][11:19]} @ {p['fut_entry']}")
                res = {"taken": True, "entry": p["fut_entry"], "stop": p["stop"], "lots": 1, "qty": lot,
                       "per_lot": margin}
            else:
                s.update(status="signal", reason="entry signal, no price / depth")
        res.setdefault("per_lot", margin)
        res.setdefault("lots", 1)
        self.alert(now, book, fut, side, res.get("entry") or ltp, res.get("stop") or stop_ref, res, u, exit_by,
                   f"{detail}; stop "
                   f"{('the channel ' + ('lower' if side == 'LONG' else 'upper') + ' line') if s.get('channel') else ('the 15m candle ' + ('low' if side == 'LONG' else 'high'))} "
                   f"{'-' if side == 'LONG' else '+'} 1 tick (0.15-2%); stop to entry after a 5m close beyond the "
                   f"{'channel' if s.get('channel') else 'flag'}, "
                   f"then hourly; exit 15:15 next trading day")

    def flag_trail5(self, now):
        """Every 5m close (+8 s): an open flag trade whose 5m candle closed beyond the flag high (long) / low
        (short) moves its stop to the entry fill (once)."""
        b5 = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
        if b5 == self.last_trail5 or now < b5 + timedelta(seconds=8):
            return
        self.last_trail5 = b5
        for book, p in self.positions():
            if book not in (BULL, BEAR) or p.get("trail_armed"):
                continue
            try:
                df = self.b.client.history(p["future"], 5, days=1)
            except AuthError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("flag 5m %s: %s", p["future"], e)
                continue
            et = datetime.fromisoformat(p["entry_time"])
            long_ = p["side"] == "LONG"
            for r in df.itertuples():
                ts = r.ts.to_pydatetime()
                if ts + timedelta(minutes=5) <= et or ts + timedelta(minutes=5) > now:
                    continue
                if p.get("channel") and p.get("flag_start"):
                    lo, _, hi = FC.lines(p["channel"], chan_x(p["flag_start"], ts))
                    edge = round(hi if long_ else lo, 2)
                else:
                    edge = p["flag_high"] if long_ else p["flag_low"]
                c = float(r.close)
                if (long_ and c > edge) or (not long_ and c < edge):
                    old = p["stop"]
                    p["stop"] = max(p["stop"], p["fut_entry"]) if long_ else min(p["stop"], p["fut_entry"])
                    p["trail_armed"] = (ts + timedelta(minutes=5)).isoformat()
                    p["at_breakeven"] = True
                    self.save()
                    self.notify(f"🛡 {T.short_name(p['future'])} [{book}] 5m close {c} beyond the "
                                f"{('channel ' + ('upper' if long_ else 'lower') + ' line') if p.get('channel') else ('flag ' + ('high' if long_ else 'low'))} {edge}: stop {old} -> entry {p['stop']}. "
                                f"From now on it follows each 1H candle's {'low' if long_ else 'high'}.")
                    break

    def flag_trail_hourly(self, fut, bars):
        for book in (BULL, BEAR):
            for p in self.book(book)["positions"]:
                if p["future"] != fut or not p.get("trail_armed"):
                    continue
                armed = datetime.fromisoformat(p["trail_armed"])
                long_ = p["side"] == "LONG"
                for b in bars:
                    if bar_end(b["ts"]) <= armed:
                        continue
                    lvl = b["low"] if long_ else b["high"]
                    if (long_ and lvl > p["stop"]) or (not long_ and lvl < p["stop"]):
                        old, p["stop"] = p["stop"], lvl
                        self.save()
                        self.notify(f"📈 {T.short_name(fut)} [{book}] 1H candle {b['ts']:%H:%M} "
                                    f"{'low' if long_ else 'high'} {lvl}: stop {old} -> {lvl}")

    # ---------- entries / exits ----------
    def open(self, book, sym, fut, side, qty, lot, tick, margin, setup, stop_pct=None, stop_fn=None, exit_by=None,
             ltp=None, extra=None):
        """Paper entry: walk the depth on our side (a buy takes the asks, a sell the bids). Returns the position."""
        try:
            d = self.b.client.depth(fut)
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("%s depth %s: %s", book, fut, e)
            d = {"bids": [], "asks": []}
        levels = d["asks"] if side == "LONG" else d["bids"]
        ref = levels[0][0] if levels else ltp
        if not ref:
            return None
        fill, note = walk_fill(levels, qty, ltp)
        if stop_fn:
            stop = stop_fn(fill)
        else:
            stop = tick_round(fill * (1 - stop_pct), tick, "down") if side == "LONG" else \
                tick_round(fill * (1 + stop_pct), tick, "up")
        bid = d["bids"][0][0] if d["bids"] else None
        ask = d["asks"][0][0] if d["asks"] else None
        sg = 1 if side == "LONG" else -1
        slip = round((fill - ref) / ref * 100 * sg, 4) if ref else None
        spread = round(ask - bid, 4) if bid and ask else None
        now = now_ist()
        p = {"spot": sym, "future": fut, "strategy": book, "side": side, "qty": qty, "lot": lot, "tick": tick,
             "spot_entry": fill, "fut_entry": fill, "stop": stop, "initial_stop": stop, "target": None,
             "breakeven_at": None, "at_breakeven": False, "stop_basis": f"{abs(fill - stop) / fill * 100:.2f}%",
             # "trail" = the 3R trail of the original books (website trade bar): never here; the flag books' own
             # trail (stop to entry, then hourly lows / highs) is "trail_rule"
             "trail": False, "trail_rule": "flag" if book in (BULL, BEAR) else None,
             "risk": round(abs(fill - stop), 4), "trail_r": None, "best_r": 0.0,
             "margin": round(margin or 0, 2), "entry_time": now.isoformat(timespec="seconds"),
             "exit_by": exit_by.isoformat(timespec="seconds") if exit_by else None, "setup": setup, "ltp": ltp,
             "exec": {"entry_ref": ref, "entry_avg": fill, "entry_slip_pct": slip,
                      "entry_slip_inr": round((fill - ref) * qty * sg, 2) if ref else "", "entry_children": 1,
                      "qty_intended": qty, "qty_filled": qty, "liq_capped": "no", "entry_spread": spread,
                      "entry_spread_pct": round(spread / ((bid + ask) / 2) * 100, 4) if spread is not None else ""}}
        p.update(extra or {})
        bk = self.book(book)
        bk["positions"].append(p)
        self.save()
        T.log_signal(now, sym, f"TRIGGER {book}", setup, f"ENTER {fut} @ {fill:.2f} | SL {stop} | exit by "
                                                         f"{(exit_by or now).strftime('%d %b %H:%M')}")
        unit = "shares" if book == SNAP else f"qty ({qty // lot} lot)" if lot > 1 else "qty"
        self.notify(f"📄 PAPER {'🔴 SHORT' if side == 'SHORT' else '🟢 LONG'} {T.short_name(sym)} [{book}]\n"
                    f"{'Cash MIS' if book == SNAP else 'Future'} {fut} {qty} {unit} @ {fill:.2f} "
                    f"(LTP {ltp}, bid {bid} / ask {ask}; {note})\n"
                    f"Stop {stop} ({p['stop_basis']}) | exit by {(exit_by or now):%d %b %H:%M}"
                    + (" or at the stop" if book != SNAP else f" ({config.SNAP_HOLD_MIN} min) or at the stop"
                       + ("; the stop trails each 15m candle" if p.get("trail_rule") == "15m" else "")) + "\n"
                    f"Margin ≈ Rs {p['margin']:,.0f} | {book} balance Rs {bk['balance']:,.0f}\n{setup}")
        log.info("ENTRY [%s] %s %s %s @ %s stop %s exit by %s", book, side, qty, fut, fill, stop, p["exit_by"])
        return p

    def monitor(self, now):
        open_ = self.positions()
        if not open_:
            if getattr(self.b.trader, "extra_prices", None):
                self.b.trader.extra_prices = {}
            return
        if time.time() - self.last_check < config.NB_CHECK_S:
            return
        self.last_check = time.time()
        try:
            q = self.b.client.ltp(sorted({p["future"] for _, p in open_}))
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("nsebooks prices: %s", e)
            return
        self.push_prices(q)
        req = self.close_requests()
        for book, p in open_:
            px = q.get(p["future"])
            why = req.get(p["future"]) or req.get(T.short_name(p["future"])) or req.get("all")
            if why and px:
                self.close(book, p, why, px)
                continue
            if px:
                p["ltp"] = px
                r0 = abs(p["fut_entry"] - p["initial_stop"])
                if r0 > 0:
                    p["best_r"] = max(p.get("best_r") or 0.0,
                                      round((px - p["fut_entry"]) * (1 if p["side"] == "LONG" else -1) / r0, 2))
            long_ = p["side"] == "LONG"
            if px and ((long_ and px <= p["stop"]) or (not long_ and px >= p["stop"])):
                if book == SNAP:                              # 18 Dec 2026: the 15m trail (even at the entry price)
                    why = "STOP" if p["stop"] == p["initial_stop"] else "TRAIL STOP"
                else:
                    why = "STOP" if p["stop"] == p["initial_stop"] else "BREAKEVEN STOP" if p["stop"] == p["fut_entry"] \
                        else "TRAIL STOP"
                self.close(book, p, why, px)
            elif p.get("exit_by") and now >= datetime.fromisoformat(p["exit_by"]):
                ends = datetime.fromisoformat(p["exit_by"])
                self.close(book, p, "15:15 SQUARE-OFF" if ends.time() == config.NB_CLOSE else
                           f"TIME EXIT ({config.SNAP_HOLD_MIN} min)", px)

    def close_requests(self):
        """Manual closes (16 Dec 2026): data/nsebooks_close.json = {"<future, short name or 'all'>": "<exit reason>"},
        written by hand. Read once at the next price check, then deleted; the named positions close there at market
        through the normal exit (depth walk, charges, Telegram, trades.csv)."""
        f = config.DATA_DIR / "nsebooks_close.json"
        if not f.exists():
            return {}
        try:
            req = json.loads(f.read_text())
        except Exception as e:  # noqa: BLE001
            log.warning("close request %s: %s", f, e)
            req = {}
        f.unlink(missing_ok=True)
        log.info("manual close request: %s", req)
        return {str(k): str(v) for k, v in req.items()} if isinstance(req, dict) else {}

    def push_prices(self, q):
        """The website's live P&L: these books' prices go into the bot's live_prices.json (merged with the four
        books' own prices by Trader.write_live_prices)."""
        try:
            self.b.trader.extra_prices = {k: v for k, v in q.items() if v}
            self.b.trader.write_live_prices(None)
        except Exception as e:  # noqa: BLE001
            log.warning("live prices: %s", e)

    def close(self, book, p, reason, ltp):
        long_ = p["side"] == "LONG"
        try:
            d = self.b.client.depth(p["future"])
            levels = d["bids"] if long_ else d["asks"]       # a long exit sells into the bids
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("exit depth %s: %s", p["future"], e)
            levels = []
        if not ltp and not levels:
            log.warning("[%s] %s: no price for the %s exit, retrying", book, p["future"], reason)
            return
        fill, note = walk_fill(levels, p["qty"], ltp)
        ref = levels[0][0] if levels else ltp
        sg = 1 if long_ else -1
        gross = round((fill - p["fut_entry"]) * p["qty"] * sg, 2)
        ch = book_charges(book, p["side"], p["fut_entry"], fill, p["qty"])
        net = round(gross - ch["total_charges"], 2)
        bk = self.book(book)
        bk["positions"] = [x for x in bk["positions"] if x is not p]
        bk["balance"] = round(bk["balance"] + net, 2)
        bk["trades"] += 1
        bk["wins"] += net > 0
        self.save()
        trig = p["stop"] if "STOP" in reason else None
        ex = {"exit_ref": ref, "exit_avg": fill, "exit_slip_pct": round((ref - fill) / ref * 100 * sg, 4) if ref else "",
              "exit_slip_inr": round((ref - fill) * p["qty"] * sg, 2) if ref else "", "exit_children": 1,
              "exit_estimated": "yes" if note == "depth" else note, "exit_type": "market",
              "exit_trigger": trig if trig is not None else "",
              "exit_trigger_slip_pct": round((trig - fill) / trig * 100 * sg, 4) if trig else "",
              "exit_trigger_slip_inr": round((trig - fill) * p["qty"] * sg, 2) if trig else ""}
        self.trade_row(book, p, reason, ltp, fill, gross, ch, net, bk["balance"], ex)
        self.notify(f"{'✅' if net > 0 else '❌'} EXIT {T.short_name(p['spot'])} [{book}] ({reason})\n"
                    f"{'Cash' if book == SNAP else 'Future'} {p['future']} @ {fill:.2f} (entry {p['fut_entry']:.2f}, "
                    f"LTP {ltp}; {note})\n"
                    f"Gross ₹{gross:,.0f} | charges ₹{ch['total_charges']:,.0f} (STT {ch['stt']:,.0f}, brokerage "
                    f"{ch['brokerage']:,.0f}, exch {ch['exch']:,.0f}, stamp {ch['stamp']:,.0f}, GST {ch['gst']:,.0f})\n"
                    f"Net P&L ₹{net:,.0f} | {book} balance ₹{bk['balance']:,.0f}")
        log.info("EXIT [%s] %s %s (%s) @ %s net %.0f", book, p["future"], p["side"], reason, fill, net)

    def trade_row(self, book, p, reason, ltp, fill, gross, ch, net, balance, ex):
        f = T.TRADES_CSV
        new = not f.exists()
        e = p.get("exec") or {}
        with f.open("a", newline="") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(T.TRADE_COLS)
            w.writerow(["PAPER", book, p["spot"], p["future"], p["side"], p["qty"], p["entry_time"], p["fut_entry"],
                        p["initial_stop"], p["stop_basis"], "", p.get("at_breakeven", False), p["fut_entry"],
                        now_ist().isoformat(timespec="seconds"), ltp if ltp else "", fill, reason, gross,
                        ch["total_charges"], net, balance, p["setup"], p.get("trail", False), ""]
                       + [e.get(k, "") for k in ("entry_ref", "entry_avg", "entry_slip_pct", "entry_slip_inr",
                                                 "entry_children", "qty_intended", "qty_filled", "liq_capped")]
                       + [ex.get(k, "") for k in ("exit_ref", "exit_avg", "exit_slip_pct", "exit_slip_inr",
                                                  "exit_children", "exit_estimated", "exit_type", "exit_trigger",
                                                  "exit_trigger_slip_pct", "exit_trigger_slip_inr")]
                       + [e.get(k, "") for k in ("entry_spread", "entry_spread_pct")]
                       + [ch[k] for k in T.CHARGE_COLS] + ["", "", ""])

    # ---------- alerts ----------
    def alert(self, now, book, sym, side, entry, stop, res, info, watch_until, detail):
        """Every signal -> alerts.csv (+ would-be tracking): entry = the fill if the book took it, else the price;
        stop as the book sets it; no target; size = the book's size (futures: lots; cash: shares)."""
        al = getattr(self.b, "alerts", None)
        if not al or not entry:
            return
        try:
            if stop is None:
                pct = config.SNAP_STOP if book == SNAP else config.GAP_STOP
                tick = (info or {}).get("spot_tick" if book == SNAP else "fut_tick") or 0.05
                stop = tick_round(entry * (1 - pct), tick, "down") if side == "LONG" else \
                    tick_round(entry * (1 + pct), tick, "up")
            if book == SNAP:
                qty = int(self.book(SNAP)["balance"] // entry)
                size, note = qty, f"{qty:,} shares ≈ ₹{qty * entry:,.0f} (1x ₹{self.book(SNAP)['balance'] / 1e5:.2f}L)"
            else:
                lot = (info or {}).get("lot") or 1
                lots = res.get("lots") or 1
                per = res.get("per_lot")
                size = lots
                note = f"{lots} lot(s) = {lots * lot:g} qty" + (f" (1-lot margin ≈ ₹{per:,.0f})" if per else "")
            short = sym.replace("NSE:", "").replace("-EQ", "")
            mv = config.ALERT_VALID_MOVE_PCT
            al.add({"id": f"{now:%Y%m%d-%H%M%S}-{short}-{ABBR[book]}", "time": now, "bot": "nse", "strategy": book,
                    "symbol": sym, "side": side, "entry": round(entry, 2), "stop": stop, "target": None,
                    "stop_pct": round(abs(entry - stop) / entry * 100, 2), "size": size, "size_note": note,
                    "valid_until": min(now + timedelta(minutes=config.ALERT_VALID_MIN), watch_until),
                    "valid_move_pct": mv * 100,
                    "invalid_above": round(entry * (1 + mv), 2) if side == "LONG" else None,
                    "invalid_below": round(entry * (1 - mv), 2) if side == "SHORT" else None,
                    "watch_until": watch_until, "rank": 1,
                    "detail": (detail + ("" if res.get("taken") is None else
                                         " | paper book: " + ("taken" if res.get("taken") else
                                                              f"not taken ({res.get('reason', '')})")))[:240]})
        except Exception as e:  # noqa: BLE001
            log.warning("alert %s %s: %s", book, sym, e)

    # ---------- reports ----------
    def report(self):
        out = []
        for b in BOOKS:
            bk = self.book(b)
            out.append(f"{b}: ₹{bk['balance']:,.0f} ({(bk['balance'] / bk['start'] - 1) * 100:+.1f}%) | "
                       f"{bk['trades']} trades, {bk['wins']} won | {len(bk['positions'])} open")
        return "\n".join(out)

    def status_text(self):
        g, s = self.st.get("gap") or {}, self.st.get("snap") or {}
        lines = [self.report(), f"Gap today: {g.get('status')} {g.get('reason') or ''} "
                                f"({len(g.get('signals') or [])} signal(s))",
                 f"Snap-back: last snapshot {s.get('last')}, {len(s.get('signals') or [])} signal(s) today",
                 f"Flags watching: " + (", ".join(f"{T.short_name(x['symbol'])} {x['side']}" for x in self.st['setups']
                                                  if x['status'] == 'watching') or "none")]
        for b, p in self.positions():
            lines.append(f"  [{b}] {p['side']} {T.short_name(p['spot'])} {p['qty']} @ {p['fut_entry']} stop {p['stop']} "
                         f"LTP {p.get('ltp')} exit by {(p.get('exit_by') or '')[5:16]}")
        return "\n".join(lines)

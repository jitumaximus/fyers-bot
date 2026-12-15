"""NSE manual-trading alerts on SPOT (cash) prices (15 Dec 2026; config.ALERTS_ON_SPOT).

The four strategies' rules (strategy.py) run on the F&O stocks' cash listings (universe "spot", NSE:<SYMBOL>-EQ):
  - hourly, right after each 1H candle closes: one 1H history call per stock -> 2H RSI arms + 1H consolidation ranges
  - every 5m (shorts) / 15m (longs) close: the armed stocks' 5m / 15m candles -> RSI divergence; one batched quote for
    the entry check (price beyond the divergence candle's open)
  - minute 12 of each 15m candle: one batched quote of every range stock; the 15m candle's open is the snapshot of a
    batched quote taken at the candle's start (no per-stock candle call); green / red so far + beyond the range
Alerts (bot.alerts) only: no paper trades. Entry / stop / target in spot prices; the stop and target follow the book
(1H: wick stop capped at 2%, 2R target unless the day opened at its extreme (trend day: trail); 2H RSI: divergence
candle stop at least 0.5%, no target). Size: shares so the loss at the stop is SPOT_ALERT_RISK, position value at most
SPOT_ALERT_MAX_VALUE. Never raises into the bot loop."""
import logging
import time
from datetime import timedelta

import config
import strategy

log = logging.getLogger("spot")


def spot_size(entry, stop):
    """(qty, note): shares for SPOT_ALERT_RISK at the stop, capped at SPOT_ALERT_MAX_VALUE of position value."""
    risk = abs(entry - stop)
    if risk <= 0 or entry <= 0:
        return 0, "—"
    by_risk = int(config.SPOT_ALERT_RISK // risk)
    by_value = int(config.SPOT_ALERT_MAX_VALUE // entry)
    qty = min(by_risk, by_value)
    if qty < 1:
        return 1, f"1 share = ₹{entry:,.0f}, ₹{risk:,.0f} at the stop (more than ₹{config.SPOT_ALERT_RISK:,.0f})"
    capped = by_value < by_risk
    return qty, (f"{qty:,} shares ≈ ₹{qty * entry:,.0f} position · ₹{qty * risk:,.0f} at the stop"
                 + (f" (capped at ₹{config.SPOT_ALERT_MAX_VALUE / 1e5:g}L, 5x)" if capped else ""))


class SpotScan:
    def __init__(self, bot):
        self.b = bot
        self.arms, self.ranges = {}, {}     # spot symbol -> arm / range (strategy.py dicts)
        self.next_refresh = None
        self.opens = {}                     # 15m candle start -> {spot symbol: price at the candle's start}
        self.seen = {}                      # (symbol, side) -> trigger candle already evaluated
        self.last5 = self.last15 = self.last_bo = self.last_snap = None

    # ---------------- universe ----------------
    def symbols(self):
        return {u["spot"]: u for u in self.b.universe.values() if u.get("spot")}

    # ---------------- hourly 1H refresh ----------------
    def refresh(self, now):
        syms = self.symbols()
        arms, ranges, next_close = {}, {}, None
        t0 = time.time()
        for i, sym in enumerate(syms):
            if i % 10 == 0:
                self.b.tick()
            try:
                df1h = self.b.client.history(sym, config.BREAKOUT_TF, days=60)
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ == "AuthError":
                    raise
                log.warning("spot 1H %s: %s", sym, e)
                continue
            nc = strategy.next_close_time(df1h, config.BREAKOUT_TF, now)
            if nc and (next_close is None or nc < next_close):
                next_close = nc
            side, rsi_val, candle = strategy.arm_state(strategy.closed_candles(strategy.resample_2h(df1h),
                                                                               config.ARM_TF, now))
            if side:
                arms[sym] = {"side": side, "rsi": rsi_val, "candle": str(candle)}
            rng = strategy.consolidation_range(strategy.closed_candles(df1h, config.BREAKOUT_TF, now))
            if rng:
                ranges[sym] = rng
        self.arms, self.ranges = arms, ranges
        self.next_refresh = (next_close + timedelta(seconds=20)) if next_close else now + timedelta(minutes=15)
        shorts = sum(a["side"] == "SHORT" for a in arms.values())
        log.info("spot refresh: %d stocks, %d short / %d long armed, %d 1H ranges (%.0f s); next %s", len(syms),
                 shorts, len(arms) - shorts, len(ranges), time.time() - t0, self.next_refresh)

    # ---------------- schedule (called from Bot.step while the market is live) ----------------
    def step(self, now):
        try:
            t = now.time()
            if not (config.MARKET_OPEN <= t < config.MARKET_CLOSE):
                return
            b15 = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
            if self.last_snap != b15 and now < b15 + timedelta(seconds=60) and self.b.universe:
                self.last_snap = b15                       # before the hourly refresh (that one takes ~90 s)
                self.snapshot(b15)
            if self.next_refresh is None or now >= self.next_refresh:
                self.refresh(now)
            in_window = config.ENTRY_START <= t < config.ENTRY_CUTOFF
            b5 = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
            if b5 != self.last5 and now >= b5 + timedelta(seconds=8):
                self.last5 = b5
                if in_window:
                    self.triggers(now, "SHORT")
            if b15 != self.last15 and now >= b15 + timedelta(seconds=8):
                self.last15 = b15
                if in_window:
                    self.triggers(now, "LONG")
            bo = b15 + timedelta(minutes=config.BREAKOUT_CHECK_MINUTE)
            if b15 != self.last_bo and bo <= now < b15 + timedelta(minutes=15):
                self.last_bo = b15
                if in_window:
                    self.breakouts(now, b15)
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ == "AuthError":
                raise
            log.exception("spot alerts step: %s", e)

    def snapshot(self, b15):
        q = self.b.client.quotes(list(self.symbols()))    # every stock: a range built after it still has its open
        self.opens = {b15: {s: float(v["lp"]) for s, v in q.items() if v.get("lp")}}

    # ---------------- 2H RSI divergence ----------------
    def triggers(self, now, side):
        tf = config.SHORT_TF if side == "SHORT" else config.LONG_TF
        book = f"2H RSI {side}"
        sigs = []
        for sym, a in sorted(self.arms.items(), key=lambda kv: kv[1]["rsi"], reverse=(side == "SHORT")):
            if a["side"] != side:
                continue
            self.b.tick()
            df = strategy.closed_candles(self.b.client.history(sym, tf, days=5), tf, now)
            sig = (strategy.short_div_trigger if side == "SHORT" else strategy.long_div_trigger)(df, now.date())
            if not sig or self.seen.get((sym, side)) == sig["trigger_ts"]:
                continue
            self.seen[(sym, side)] = sig["trigger_ts"]
            sig["detail"] = f"2H RSI {a['rsi']:.1f} | {sig['detail']}"
            sigs.append((sym, sig))
        if not sigs:
            return
        quotes = self.b.client.quotes([s for s, _ in sigs])
        for rank, (sym, sig) in enumerate(sigs, 1):
            self.alert(now, book, sym, sig, quotes.get(sym) or {}, rank, sig["trigger_ts"])

    # ---------------- minute-12 1H breakouts ----------------
    def breakouts(self, now, b15):
        opens = self.opens.get(b15)
        if not opens:
            log.info("spot breakouts %s: no snapshot of the 15m open (started mid-candle): skipped", b15.strftime("%H:%M"))
            return
        quotes = self.b.client.quotes(list(self.ranges))
        rank = {"1H BREAKOUT": 0, "1H BREAKDOWN": 0}
        out = []
        for sym, rng in self.ranges.items():
            v = quotes.get(sym) or {}
            ltp, o15 = float(v.get("lp") or 0), opens.get(sym)
            if not ltp or not o15:
                continue
            sig = strategy.breakout_trigger(rng, o15, ltp)
            if sig:
                strength = ltp / rng["high"] if sig["side"] == "LONG" else rng["low"] / ltp
                out.append((strength, sym, sig, v))
        for _, sym, sig, v in sorted(out, key=lambda x: -x[0]):              # strongest break first
            book = "1H BREAKOUT" if sig["side"] == "LONG" else "1H BREAKDOWN"
            rank[book] += 1
            sig["detail"] = sig["detail"].replace("15m open", "15m open (spot)")
            self.alert(now, book, sym, sig, v, rank[book], self.ranges[sym]["to"])

    # ---------------- the alert ----------------
    def alert(self, now, book, sym, sig, quote, rank, key):
        b = self.b
        try:
            if (book, sym, str(key)) in b.alert_seen:
                return
            side, ltp = sig["side"], float(quote.get("lp") or 0)
            if not ltp:
                return
            if sig.get("entry_below") and not ltp < sig["entry_below"] or \
                    sig.get("entry_above") and not ltp > sig["entry_above"]:
                return                                     # the 2H RSI entry check fails: not valid now
            b.alert_seen.add((book, sym, str(key)))
            tick = self.symbols().get(sym, {}).get("spot_tick") or 0.05
            rsi_book = book.startswith("2H RSI")
            if rsi_book:
                trail = config.RSI_ALWAYS_TRAIL
            else:
                o, h, l = (float(quote.get(k) or 0) for k in ("open_price", "high_price", "low_price"))
                trail = bool(o and h and l and strategy.open_at_extreme(side, o, max(h, ltp), min(l, ltp))[0])
            min_stop = config.SHORT_MIN_STOP_PCT if book == "2H RSI SHORT" else \
                config.LONG_MIN_STOP_PCT if book == "2H RSI LONG" else 0.0
            max_stop = None if rsi_book else config.BREAKOUT_MAX_STOP_PCT
            lv = strategy.levels(side, ltp, sig["stop_ref"], 1e15, 1, tick, trail, min_stop, max_stop)
            if not lv:
                return
            qty, note = spot_size(ltp, lv["stop"])
            mv = config.ALERT_VALID_MOVE_PCT
            close = now.replace(hour=15, minute=30, second=0, microsecond=0)
            short = sym.replace("NSE:", "").replace("-EQ", "")
            b.alerts.add({
                "id": f"{now:%Y%m%d-%H%M%S}-{short}-{''.join(w[0] for w in book.split())}",
                "time": now, "bot": "nse", "strategy": book, "symbol": sym, "side": side, "entry": ltp,
                "stop": lv["stop"], "target": lv["target"], "stop_pct": round(abs(ltp - lv["stop"]) / ltp * 100, 2),
                "size": qty, "size_note": note,
                "valid_until": min(now + timedelta(minutes=config.ALERT_VALID_MIN), close),
                "valid_move_pct": mv * 100,
                "invalid_above": round(ltp * (1 + mv), 2) if side == "LONG" else None,
                "invalid_below": round(ltp * (1 - mv), 2) if side == "SHORT" else None,
                "watch_until": close, "rank": rank, "detail": (sig.get("detail") or "")[:240]})
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ == "AuthError":
                raise
            log.warning("spot alert %s %s: %s", book, sym, e)


def is_spot(sym):
    return str(sym or "").endswith("-EQ")


def qty_for_outcome(a, lots_qty):
    """Would-be trade size: spot alerts carry shares in "size"; futures alerts (before 15 Dec spot switch) lots."""
    if is_spot(a.get("symbol")):
        try:
            return float(a.get("size") or 0)
        except (TypeError, ValueError):
            return 0.0
    return lots_qty(a)


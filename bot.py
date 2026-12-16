"""Main loop. SIGNAL_SOURCE=FUTURES (default): scans the futures (stocks + indices) and every signal, stop, target and
order-book check uses the future's own price. SIGNAL_SOURCE=SPOT: scans stock spot prices, trades their futures.
Squares off at 15:15."""
import json
import logging
import os
import time
import traceback
from datetime import datetime, time as dtime, timedelta

import alerts
import config
import spot_alerts
import straddle
import nsebooks
import execution
import strategy
import fyers_client
from fyers_client import AuthError, FyersClient, now_ist
from telegram_bot import Telegram
import re
from trader import BOOKS, Trader, charges, equity_charges, label, log_candidate, log_signal

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                    handlers=[logging.FileHandler(config.DATA_DIR / "bot.log"), logging.StreamHandler()])
log = logging.getLogger("bot")


class FyersLiveVenue:
    """Live IOC limit children on the future (execution.run_entry). A rejected or failed child counts as unfilled."""

    def __init__(self, client, fut):
        self.client, self.fut = client, fut

    def book(self):
        d = self.client.depth(self.fut)
        return d["bids"], d["asks"]

    def ioc(self, side, price, qty, book=None):
        try:
            oid = self.client.place_order(self.fut, int(qty), 1 if side == "LONG" else -1, 1,
                                          limit_price=round(price, 2), validity="IOC")
        except Exception as e:
            log.warning("IOC child %s %s @ %s: %s", self.fut, qty, price, e)
            return 0, None
        status, px, filled = None, 0.0, 0.0
        for _ in range(10):                 # an IOC is final at once; poll briefly for the order book to show it
            status, px, filled = self.client.order_fill(oid)
            if status in (2, 1, 5):
                break
            time.sleep(0.3)
        return filled, (px or None)


OPEN_CANDLE_END = dtime(9, 20)   # end of the first 5m candle (the OPEN 5m check must run before it)


def margins_file():
    return config.DATA_DIR / "lot_margins.json"   # prefetched 1-lot margins (not a secret: margins and prices)


MARGIN_PREFETCH_BY = dtime(9, 19, 15)   # a morning prefetch must stop by then (the 09:19:30 check comes first)


def alert_qty(a):
    """Units of an NSE alert's suggested size, from its size_note ("2 lot(s) = 3650 qty ..." / "1 lot (500) needs ..."
    / "1 lot = 500 ...")."""
    m = re.search(r"= ([\d.]+) qty", a.get("size_note") or "") or re.search(r"1 lot \((\d+)\)", a.get("size_note") or "") \
        or re.search(r"1 lot = (\d+)", a.get("size_note") or "")
    return float(m.group(1)) if m else 0.0


def alert_day_at(a, hh, mm):
    d = datetime.fromtimestamp(a["time_ts"], fyers_client.IST)
    return d.replace(hour=hh, minute=mm, second=0, microsecond=0).timestamp()


def floor_to(dt, minutes):
    return dt.replace(minute=dt.minute - dt.minute % minutes, second=0, microsecond=0)


class Bot:
    # defaults for instances built without __init__ (tests): no alerts, 09:19:30 labels
    alerts = None
    alert_seen = frozenset()
    last_alert_track = 0.0
    preopen_day = None
    open_label, open_at = "OPEN 5m", "09:19:30"
    outcomes = None
    last_outcome_pass = 0.0
    spot = None
    straddle = None
    nb = None

    def __init__(self):
        self.tg = Telegram()
        self.client = FyersClient()
        self.trader = Trader(self.client, self.tg.send)
        self.trader.sleep = self.exec_sleep   # exit child orders: keep monitoring between them
        self.universe = {}
        self.universe_day = None
        self.arms = {}                 # symbol -> {"side", "rsi", "candle"}   (2H RSI)
        self.ranges = {}               # symbol -> {"high", "low", "pct", ...}  (1H consolidation)
        self.last_bo = None            # 15m candle already checked for breakouts
        self.open_bo_day = None        # day the 09:19:30 OPEN 5m breakout check ran (or was missed)
        self.standby = {}              # book -> ranked 09:19:30 candidates waiting for the book to be free (to 09:45)
        self.lot_margins = self.load_margins()   # future -> {"margin", "price", "at"} (1 lot, for the ranking)
        self.margin_evening_day = self.margin_morning_day = None   # days the 1-lot margin prefetch ran
        self.next_arm_refresh = None   # None = refresh as soon as possible
        self.last_seen = {}            # (symbol, side) -> trigger candle already evaluated
        self.last5 = self.last15 = None
        self.last_poll = 0.0
        self.login_prompted = None
        self.last_square_try = 0.0
        self.summary_sent = None
        self.market_live = None        # date on which live candles were seen
        self.last_live_check = 0.0
        self.no_data_noted = None
        # 15 Dec 2026: manual-trading alerts (alerts.py) and the 1-minute opening entry (config.OPEN_MODE "1m")
        # 16 Dec 2026: confidence score per alert (confidence.py) from the live outcomes resolved before it
        self.alerts = alerts.Alerts(self.tg.send, config.DATA_DIR, "nse", config.ALERTS_SETTINGS, config.ALERTS_TG_MAX,
                                    short=lambda s: s.replace("NSE:", "").replace("-EQ", ""), conf="nse",
                                    direction=self.nifty_direction, outcomes=lambda: self.outcomes.rows.values())
        self.nifty_dir = (0.0, "")
        self.alert_seen = set()        # (book, symbol, setup key) already alerted
        self.last_alert_track = 0.0
        self.preopen_day = None        # day the pre-open 1H range refresh ran
        # would-be trade of every alert (alerts.Outcomes -> data/alert_outcomes.csv): paper-book exits on 1m candles,
        # forced close 15:15, real charges, the alert's suggested size; NSE fills at the level (paper slippage ~0)
        # 15 Dec 2026: spot alerts (NSE:<SYMBOL>-EQ) -> equity intraday charges and the shares in "size"
        self.outcomes = alerts.Outcomes(
            config.DATA_DIR, lambda side, e, x, q, sym: (equity_charges if spot_alerts.is_spot(sym) else charges)(
                side, e, x, q)["total_charges"],
            lambda a: spot_alerts.qty_for_outcome(a, alert_qty),
            # 16 Dec 2026: the nsebooks books' alerts end at their own exit time (60 min / 15:15 / next day 15:15)
            lambda a: a["watch_until_ts"] if a.get("strategy") in nsebooks.BOOKS and a.get("watch_until_ts")
            else alert_day_at(a, 15, 15))
        self.spot = spot_alerts.SpotScan(self) if config.ALERTS_ON_SPOT else None
        self.straddle = straddle.Straddle(self) if config.STRADDLE_ENABLED else None   # NIFTY STRADDLE (15 Dec 2026)
        # 16 Dec 2026: BIG GAP SHORT, SNAP-BACK 3%, BULL / BEAR FLAG MIDLINE paper books (nsebooks.py)
        self.nb = nsebooks.Books(self) if config.NSEBOOKS_ENABLED else None
        self.last_outcome_pass = 0.0
        self.open_label, self.open_at = "OPEN 5m", "09:19:30"

    # ---------------- helpers ----------------
    def nifty_direction(self):
        """Alert confidence band: NIFTY 50 above / below the day's open ("up" / "down"); one quote, cached 60 s."""
        if time.time() - self.nifty_dir[0] < 60:
            return self.nifty_dir[1]
        v = self.client.quotes([config.CONF_DIRECTION_INDEX]).get(config.CONF_DIRECTION_INDEX) or {}
        lp, op = float(v.get("lp") or 0), float(v.get("open_price") or 0)
        d = "" if not (lp and op) else "up" if lp >= op else "down"
        self.nifty_dir = (time.time(), d)
        return d

    def is_market_live(self, now):
        """No holiday list: the market counts as open once Fyers returns a candle dated today."""
        today = now.date()
        if self.market_live == today:
            return True
        open_check = now.replace(hour=config.MARKET_OPEN.hour, minute=config.MARKET_OPEN.minute + 1,
                                 second=0, microsecond=0)
        retry = 20 if now.time() < OPEN_CANDLE_END else 300   # don't miss the 09:19:30 OPEN 5m check
        if now < open_check or not self.universe or time.time() - self.last_live_check < retry:
            return False
        self.last_live_check = time.time()
        ref = next((s for s, v in self.universe.items() if v["underlying"] == "RELIANCE"), next(iter(self.universe)))
        df = self.client.history(ref, config.SHORT_TF, days=1)
        if not df.empty and (df["ts"].dt.date == today).any():
            self.market_live = today
            self.tg.send("📈 Market data is live — scanning for setups.")
            return True
        if now.time() >= config.MARKET_OPEN.replace(minute=30) and self.no_data_noted != today:
            self.no_data_noted = today
            self.tg.send("😴 No live data from Fyers today — looks like a holiday. I'll keep checking every 5 minutes.")
        return False

    def tick(self):
        """Light work that must keep running during long scans: commands + position monitoring."""
        for m in self.tg.messages():
            self.handle_command(m)
        if self.trader.positions() and time.time() - self.last_poll >= config.POSITION_POLL_SECONDS:
            self.last_poll = time.time()
            self.trader.check_all()
        if self.straddle:
            self.straddle.monitor()            # leg stops every 3 s, also during long scans
        if self.nb:
            self.nb.tick()                     # stops / time exits, the 09:20 gap check, the 5m snapshots
        if self.alerts:
            self.alerts.flush()
            self.track_alerts()
            self.outcome_pass()

    def outcome_pass(self):
        """Every 5 min (and at start): the would-be trades of the alerts not finished yet, on today's 1m candles
        (one history call per symbol). Runs whether alerts are on or off (they are recorded either way)."""
        if not self.outcomes or time.time() - self.last_outcome_pass < 300:
            return
        self.last_outcome_pass = time.time()
        due = [a for a in self.outcomes.due(list(self.alerts.live.values())) if a["strategy"] != straddle.BOOK]
        if not due:
            return
        by = {}
        for a in due:
            by.setdefault(a["symbol"], []).append(a)
        n = 0
        for sym, lst in by.items():
            self.tick()
            days = max(1, min(5, int((time.time() - min(a["time_ts"] for a in lst)) // 86400) + 1))
            try:
                df = self.client.history(sym, 1, days=days)
            except AuthError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("alert outcome candles %s: %s", sym, e)
                continue
            cs = [{"t": int(r.ts.timestamp()), "o": float(r.open), "h": float(r.high), "l": float(r.low),
                   "c": float(r.close)} for r in df.itertuples()] if not df.empty else []
            for a in lst:
                n += self.outcomes.update(a, cs) is not None
        self.outcomes.save()
        log.info("alert outcomes: %d of %d alerts updated (%d symbols)", n, len(due), len(by))

    def alerts_on(self):
        return bool(self.alerts) and config.ALERTS_ENABLED and self.alerts.enabled()

    def track_alerts(self):
        """Every 30 s from 09:15 to 15:31: one batched price call for the alerts still followed (alerts_status.json)."""
        if time.time() - self.last_alert_track < 30:
            return
        self.last_alert_track = time.time()
        t = now_ist().time()
        if not (config.MARKET_OPEN <= t <= dtime(15, 31)):
            return
        rows = self.outcomes.rows.values() if self.outcomes else []
        syms = sorted(set(self.alerts.watched()) | {r["symbol"] for r in rows if r.get("status") == "live"})
        if not syms:
            return
        try:
            px = self.client.ltp(syms)
            self.alerts.track(px)
            if self.outcomes:
                self.outcomes.mark(px)
                self.outcomes.save()
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("alert status prices: %s", e)

    def send_alert(self, now, book, sym, sig, quote, rank, key):
        """One manual-trading alert for a valid signal (alerts.py), independent of the paper book. Entry = the LTP now;
        stop / target as the book would set them for a Rs 2.5L account (levels(): candle / range stop, RSI minimum
        0.5%, 1H cap 2%, 10%-of-account cap); 1H books: a 2R target unless it is a trend day (quote open vs day high /
        low), 2H RSI books: no target. Size = margin lots for ALERT_CAPITAL. Never raises."""
        try:
            if (book, sym, str(key)) in self.alert_seen:
                return
            info, side = self.universe[sym], sig["side"]
            v = quote or (self.client.quotes([sym]).get(sym) or {})
            ltp = float(v.get("lp") or 0)
            if not ltp:
                return
            if sig.get("entry_below") and not ltp < sig["entry_below"] or \
                    sig.get("entry_above") and not ltp > sig["entry_above"]:
                return                               # the 2H RSI entry check fails: not a valid signal now
            self.alert_seen.add((book, sym, str(key)))
            lot, tick = info["lot"], info["tick"]
            per_lot = self.margin_estimate(sym, ltp)
            if not per_lot:
                try:
                    per_lot = self.client.margin(info["future"], lot, side)
                except AuthError:
                    raise
                except Exception:  # noqa: BLE001
                    per_lot = None
            lots = strategy.lots_for(config.ALERT_CAPITAL, per_lot, config.MAX_LOTS) if per_lot else 0
            qty = lots * lot if lots else lot
            rsi_book = book.startswith("2H RSI")
            if rsi_book:
                trail = config.RSI_ALWAYS_TRAIL
            else:
                o, h, l = (float(v.get(k) or 0) for k in ("open_price", "high_price", "low_price"))
                trail = bool(o and h and l and strategy.open_at_extreme(side, o, max(h, ltp), min(l, ltp))[0])
            min_stop = config.SHORT_MIN_STOP_PCT if book == "2H RSI SHORT" else \
                config.LONG_MIN_STOP_PCT if book == "2H RSI LONG" else 0.0
            max_stop = None if rsi_book else config.BREAKOUT_MAX_STOP_PCT
            lv = strategy.levels(side, ltp, sig["stop_ref"], config.MAX_LOSS_PCT * config.ALERT_CAPITAL, qty, tick,
                                 trail, min_stop, max_stop)
            if not lv:
                return
            mv = config.ALERT_VALID_MOVE_PCT
            close = now.replace(hour=15, minute=30, second=0, microsecond=0)
            cap = f"₹{config.ALERT_CAPITAL / 1e5:g}L"
            size_note = (f"{lots} lot(s) = {qty:g} qty for {cap} (1-lot margin ≈ ₹{per_lot:,.0f})" if lots else
                         f"1 lot ({lot}) needs ₹{per_lot:,.0f}, more than {cap}" if per_lot else
                         f"1 lot = {lot} (margin not known)")
            short = sym.replace("NSE:", "")
            self.alerts.add({
                "id": f"{now:%Y%m%d-%H%M%S}-{short}-{''.join(w[0] for w in book.split())}",
                "time": now, "bot": "nse", "strategy": book, "symbol": sym, "side": side, "entry": ltp,
                "stop": lv["stop"], "target": lv["target"], "stop_pct": round(abs(ltp - lv["stop"]) / ltp * 100, 2),
                "size": lots, "size_note": size_note,
                "valid_until": min(now + timedelta(minutes=config.ALERT_VALID_MIN), close),
                "valid_move_pct": mv * 100, "invalid_above": round(ltp * (1 + mv), 2) if side == "LONG" else None,
                "invalid_below": round(ltp * (1 - mv), 2) if side == "SHORT" else None, "watch_until": close,
                "rank": rank, "detail": (sig.get("detail") or "")[:240]})
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("alert %s %s: %s", book, sym, e)

    def prompt_login(self):
        self.tg.send("🔑 Fyers login needed.\n1) Open this link and log in:\n" + self.client.login_url() +
                     "\n2) You'll land on a page — copy its full address and paste it here.")
        self.login_prompted = now_ist().date()

    def handle_command(self, text):
        t = text.lower()
        try:
            if "auth_code" in text:
                self.client.complete_login(text)
                self.tg.send(f"✅ Logged in. Mode: {'PAPER' if self.trader.paper else '⚠️ LIVE'}. "
                             + self.books_line() + f", total balance ₹{self.trader.total_balance():,.0f}")
                self.next_arm_refresh = None
            elif t == "/login":
                self.prompt_login()
            elif t == "/straddle" and self.straddle:
                self.tg.send(self.straddle.status_text())
            elif t == "/straddleresume" and self.straddle:
                self.tg.send(self.straddle.resume())
            elif t == "/books" and self.nb:
                self.tg.send(self.nb.status_text())
            elif t.startswith("/alerts"):
                self.tg.send(alerts.command(config.ALERTS_SETTINGS, t))
            elif t == "/status":
                st = self.trader.state
                lines = [f"Mode: {'PAPER' if self.trader.paper else 'LIVE'} | {'⏸ PAUSED' if st['paused'] else '▶️ running'}"]
                for b in BOOKS:
                    bk = st["books"][b]
                    p = bk["position"]
                    if p:
                        locked = f" (trailing, {p['trail_r'] - config.TRAIL_GAP_R}R locked)" if p.get("trail_r") else \
                            " (at entry)" if p["at_breakeven"] else ""
                        tp = p["target"] if p.get("target") is not None else "none (trailing)"
                    pos = (f"{p['side']} {p['future']} qty {p['qty']} @ {p['fut_entry']} | SL {p['stop']}{locked} | TP {tp}"
                           if p else "no position")
                    lines.append(f"\n{label(b)}{' (retired: alerts only)' if self.trader.retired(b) else ''}: ₹{bk['balance']:,.0f} (day start ₹{bk['day_start_balance']:,.0f}), "
                                 f"{bk['day_trades']} trade(s) today\n  {pos}")
                lines.append(f"\nArmed: {sum(a['side'] == 'SHORT' for a in self.arms.values())} short, "
                             f"{sum(a['side'] == 'LONG' for a in self.arms.values())} long | 1H ranges: {len(self.ranges)}")
                if self.nb:
                    lines.append("\n" + self.nb.status_text())
                if self.straddle:
                    lines.append("\n" + self.straddle.status_text())
                self.tg.send("\n".join(lines))
            elif t == "/summary":
                self.tg.send(f"📊 Results since {self.trader.state['books_since'][:10]} "
                             f"(each strategy started with ₹{config.STARTING_CAPITAL:,.0f})\n" + self.trader.report())
            elif t == "/armed":
                lines = [f"{a['side']:5} {s.replace('NSE:', '')}  RSI {a['rsi']:.1f}"
                         for s, a in sorted(self.arms.items(), key=lambda kv: kv[1]["side"])]
                lines += [f"RANGE {s.replace('NSE:', '')}  {r['low']}-{r['high']} ({r['pct'] * 100:.2f}%)"
                          for s, r in self.ranges.items()]
                text = "\n".join(lines) or "Nothing armed right now."
                for i in range(0, len(text), 3500):   # Telegram message size limit
                    self.tg.send(text[i:i + 3500])
            elif t == "/pause":
                self.trader.state["paused"] = True
                self.trader.save()
                self.tg.send("⏸ Paused: no new entries. Open positions are still managed.")
            elif t == "/resume":
                self.trader.state["paused"] = False
                self.trader.save()
                self.tg.send("▶️ Resumed.")
            elif t == "/exit":
                self.trader.square_off("MANUAL EXIT")
            else:
                self.tg.send("Commands: /status /summary /armed /pause /resume /exit /login /alerts [on|off|nse on|nse off] /straddle /straddleresume /books")
        except Exception as e:
            self.tg.send(f"⚠️ {e}")

    # ---------------- 2H arming ----------------
    def refresh_arms(self, now):
        """Hourly: one 1H history call per symbol feeds the 2H RSI arms and the 1H consolidation ranges."""
        new_arms, new_ranges, next_close = {}, {}, None
        for i, sym in enumerate(self.universe):
            if i % 10 == 0:
                self.tick()
            df1h = self.client.history(sym, config.BREAKOUT_TF, days=60)
            nc = strategy.next_close_time(df1h, config.BREAKOUT_TF, now)
            if nc and (next_close is None or nc < next_close):
                next_close = nc
            # 2H RSI arming
            closed2h = strategy.closed_candles(strategy.resample_2h(df1h), config.ARM_TF, now)
            side, rsi_val, candle = strategy.arm_state(closed2h)
            if side:
                new_arms[sym] = {"side": side, "rsi": rsi_val, "candle": str(candle)}
                old = self.arms.get(sym)
                if not old or old["candle"] != str(candle):
                    log_signal(now, sym, f"ARM_{side}", f"2H {candle:%d-%b %H:%M} RSI {rsi_val:.1f}", "armed")
            # 1H consolidation
            rng = strategy.consolidation_range(strategy.closed_candles(df1h, config.BREAKOUT_TF, now))
            if rng:
                new_ranges[sym] = rng
                old = self.ranges.get(sym)
                if not old or old["to"] != rng["to"]:
                    log_signal(now, sym, "RANGE_1H", f"{rng['low']}-{rng['high']} ({rng['pct'] * 100:.2f}%)", "watching")
        self.ranges = new_ranges
        self.arms = new_arms
        # refresh again right after the forming 1H candle closes
        open_dt = now.replace(hour=config.MARKET_OPEN.hour, minute=config.MARKET_OPEN.minute, second=0, microsecond=0)
        if next_close:
            self.next_arm_refresh = next_close + timedelta(seconds=20)
        elif now < open_dt:
            self.next_arm_refresh = open_dt + timedelta(minutes=1)
        elif now.time() >= config.MARKET_CLOSE:
            self.next_arm_refresh = open_dt + timedelta(days=1)   # tomorrow (the day rollover also resets it)
        else:
            self.next_arm_refresh = now + timedelta(minutes=15)
        shorts = sum(a["side"] == "SHORT" for a in new_arms.values())
        log.info("refreshed: %d short armed, %d long armed, %d 1H ranges; next %s", shorts,
                 len(new_arms) - shorts, len(new_ranges), self.next_arm_refresh)

    # ---------------- candidates.csv ----------------
    def candidate(self, now, book, sym, side, check, rank, res=None, reason="", **nums):
        """One row per setup that passed at a check, taken or not (trader.CAND_COLS). res = try_enter's result."""
        res = res or {}
        row = {"time": now.strftime("%Y-%m-%d %H:%M:%S"), "bot": "fyers-bot", "book": book, "symbol": sym,
               "side": side, "check": check, "rank": rank}
        row.update(nums)
        row.update({k: v for k, v in res.items() if k not in ("taken", "reason")})
        row["taken"] = "yes" if res.get("taken") else "no"
        row["reason"] = "" if res.get("taken") else (res.get("reason") or reason)
        for k, v in row.items():
            if isinstance(v, float):
                row[k] = round(v, 3) if k.endswith("_pct") else round(v, 4)
            elif hasattr(v, "strftime"):
                row[k] = v.strftime("%Y-%m-%d %H:%M")
        log_candidate(row)

    @staticmethod
    def pct(x):
        return None if x is None else x * 100

    def bo_nums(self, side, rng, ltp, sig=None, tick=0.0, **more):
        """Range numbers shared by the opening and minute-12 rows."""
        out = {"range_low": rng["low"], "range_high": rng["high"], "ltp": ltp,
               "beyond_pct": self.pct(strategy.beyond_range(side, rng, ltp)) if ltp else None}
        if sig:
            out["stop_candle"] = sig["stop_ref"] + (tick if side == "SHORT" else -tick)
        out.update(more)
        return out

    # ---------------- triggers ----------------
    def check_triggers(self, now, side):
        tf = config.SHORT_TF if side == "SHORT" else config.LONG_TF
        book = f"2H RSI {side}"
        check = f"{tf}m close"
        armed = [s for s, a in self.arms.items() if a["side"] == side]
        armed.sort(key=lambda s: self.arms[s]["rsi"], reverse=(side == "SHORT"))  # most extreme first
        rank = 0
        alerts_on = self.alerts_on()       # 15 Dec 2026: a busy / retired book still alerts every valid signal
        for sym in armed:
            self.tick()
            if not self.trader.can_enter(book) and not alerts_on:
                return
            df = strategy.closed_candles(self.client.history(sym, tf, days=5), tf, now)
            if config.RSI_ENTRY == "divergence":
                sig = (strategy.short_div_trigger if side == "SHORT" else strategy.long_div_trigger)(df, now.date())
            else:
                sig = (strategy.short_trigger if side == "SHORT" else strategy.long_trigger)(df, now.date())
            if not sig or self.last_seen.get((sym, side)) == sig["trigger_ts"]:
                continue
            self.last_seen[(sym, side)] = sig["trigger_ts"]
            rank += 1
            tick = self.universe[sym]["tick"]
            nums = dict(sig.get("cand") or {}, arm_rsi=round(self.arms[sym]["rsi"], 2),
                        stop_candle=sig["stop_ref"] + (tick if side == "SHORT" else -tick))
            if alerts_on:
                self.send_alert(now, book, sym, sig, None, rank, sig["trigger_ts"])
            if not self.trader.can_enter(book):
                why = "book retired (alerts only)" if book in config.RETIRED_BOOKS else "book busy"
                log_signal(now, sym, f"TRIGGER {book}", sig["detail"], f"no paper trade: {why}")
                self.candidate(now, book, sym, side, check, rank, reason=why, **nums)
                continue
            if side == "SHORT" and self.trader.in_cooldown(book, sym, config.SHORT_COOLDOWN_MIN, now):
                log_signal(now, sym, f"TRIGGER {book}", sig["detail"],
                           f"skipped: cooldown ({config.SHORT_COOLDOWN_MIN} min after the last {sym} short)")
                self.candidate(now, book, sym, side, check, rank, reason="cooldown", **nums)
                continue
            res = self.try_enter(now, sym, sig, book, f"2H RSI {self.arms[sym]['rsi']:.1f} | {sig['detail']}")
            self.candidate(now, book, sym, side, check, rank, res, **nums)

    def check_breakouts(self, now, candle_ts):
        """Minute 12 of each 15m candle: consolidating futures trading above (breakout) or below (breakdown) their
        1H range; the 15m candle must be green (long) / red (short) so far. Strongest break first. 15 Dec 2026: every
        valid break is also a manual-trading alert (send_alert), so with alerts on the 15m candle is checked even when
        the book is busy; a busy book (or one filled earlier in this check) gets a candidates.csv row per break. One
        quote call gives every range's LTP and day open / high / low (the alert's trend-day check)."""
        if not self.ranges:
            return
        quotes = self.client.quotes(list(self.ranges))
        prices = {s: float(v["lp"]) for s, v in quotes.items()}

        def strength(s):
            p, r = prices.get(s) or 0, self.ranges[s]
            return p / r["high"] if p > r["high"] else (r["low"] / p if 0 < p < r["low"] else 0)
        outside = [s for s in self.ranges if strength(s) > 1]
        outside.sort(key=strength, reverse=True)  # strongest break first
        check, taken, rank = "15m min 12", {}, {"1H BREAKOUT": 0, "1H BREAKDOWN": 0}
        alerts_on = self.alerts_on()

        def busy_why(book):
            return "ranked lower" if taken.get(book) else "book busy"
        for sym in outside:
            self.tick()
            rng, p = self.ranges[sym], prices.get(sym) or 0
            book = "1H BREAKOUT" if p > rng["high"] else "1H BREAKDOWN"
            side = "LONG" if book == "1H BREAKOUT" else "SHORT"
            busy = bool(taken.get(book)) or not self.trader.can_enter(book) or config.BO_OPENING_ONLY
            if busy and not alerts_on:
                rank[book] += 1
                self.candidate(now, book, sym, side, check, rank[book], reason=busy_why(book),
                               **self.bo_nums(side, rng, p, candle_colour="not checked"))
                continue
            df15 = self.client.history(sym, config.LONG_TF, days=1)
            row = df15[df15["ts"] == candle_ts] if not df15.empty else df15
            if row.empty:
                if busy:
                    rank[book] += 1
                    self.candidate(now, book, sym, side, check, rank[book], reason=busy_why(book),
                                   **self.bo_nums(side, rng, p, candle_colour="not checked"))
                continue
            ltp = p if busy else self.client.ltp([sym]).get(sym)
            c_open = float(row["open"].iloc[0])
            sig = strategy.breakout_trigger(rng, c_open, ltp)
            if not sig:
                if busy:
                    rank[book] += 1
                    self.candidate(now, book, sym, side, check, rank[book], reason=busy_why(book),
                                   **self.bo_nums(side, rng, ltp, candle_open=c_open,
                                                  candle_colour="green" if ltp and ltp > c_open else "red"))
                continue
            book = "1H BREAKOUT" if sig["side"] == "LONG" else "1H BREAKDOWN"
            rank[book] += 1
            nums = self.bo_nums(sig["side"], rng, ltp, sig, self.universe[sym]["tick"], candle_open=c_open,
                                candle_colour="green" if sig["side"] == "LONG" else "red", range_pct=self.pct(rng["pct"]))
            if alerts_on:
                self.send_alert(now, book, sym, sig, dict(quotes.get(sym) or {}, lp=ltp), rank[book], rng["to"])
            if taken.get(book) or not self.trader.can_enter(book) or config.BO_OPENING_ONLY:
                why = "opening entries only (alerts)" if config.BO_OPENING_ONLY else busy_why(book)
                self.candidate(now, book, sym, sig["side"], check, rank[book], reason=why, **nums)
                continue
            res = self.try_enter(now, sym, sig, book, sig["detail"] + f" | rank {rank[book]} (strongest break first)")
            self.candidate(now, book, sym, sig["side"], check, rank[book], res, **nums)
            if res.get("taken"):
                taken[book] = sym

    def check_open_breakouts(self, now, tf="5m"):
        """Once a day at 09:19:30 (config.BREAKOUT_OPEN_CHECK): 1H ranges (yesterday's last 3 closed 1H candles) broken
        at the open, with the first 5m candle green (breakout) / red (breakdown) so far. Ignores ENTRY_START.
        One quote call gives every symbol's LTP, today's open / high / low (at 09:19:30 the first 5m candle's) and
        volume (a symbol whose quote lacks the OHLC falls back to its 5m candle). Only breaks whose first 5m move
        (LTP vs the 09:15 open) is within OPEN_BO_MIN/MAX_MOVE_PCT qualify. Per book: margin skip (prefetched 1-lot
        margin), then strategy.rank_open (liquidity half, tightest range, tightest stop); the top one is entered, the
        untried ones go on the standby list (self.standby, see check_standby).
        tf "1m" (15 Dec 2026, config.OPEN_MODE): the same scan at 09:15:50 on the first 1-minute candle (the quote's
        day open / high / low then = the first minute's OHL); no history fallback (a symbol without quote OHLC is
        skipped); stop 0.15%-0.5% (OPEN_1M_*); logged "OPEN 1M". The quotes must carry today's trading date (tt),
        else the market is not open today (holiday) and nothing is done."""
        self.standby = {}
        one = tf == "1m"
        lbl, end = ("OPEN 1M", config.OPEN_1M_END) if one else ("OPEN 5m", OPEN_CANDLE_END)
        self.open_label, self.open_at = lbl, "09:15:50" if one else "09:19:30"
        if not self.ranges:
            log.info("%s check: no 1H ranges", lbl)
            return
        t_scan = time.time()
        quotes = self.client.quotes(list(self.ranges))
        if one:
            midnight = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
            live = sum(1 for v in quotes.values() if int(float(v.get("tt") or 0)) >= midnight - 6 * 3600)
            if not live:
                log.info("OPEN 1M check: no quote dated today (%d quotes): market not open, nothing done", len(quotes))
                return
        first = now.replace(hour=config.MARKET_OPEN.hour, minute=config.MARKET_OPEN.minute, second=0, microsecond=0)
        check, cands, broken, no_ohlc = f"{lbl} {self.open_at}", [], 0, 0
        for sym, rng in self.ranges.items():
            v = quotes.get(sym) or {}
            ltp = float(v.get("lp") or 0)
            if not ltp or rng["low"] <= ltp <= rng["high"]:
                continue
            broken += 1
            o, h, l = (float(v.get(k) or 0) for k in ("open_price", "high_price", "low_price"))
            if not (o and h and l and l <= min(o, ltp) and max(o, ltp) <= h):   # missing or inconsistent quote OHLC
                if one:
                    no_ohlc += 1
                    continue                 # OPEN 1M: no per-symbol history call
                self.tick()
                df5 = self.client.history(sym, config.SHORT_TF, days=1)
                row = df5[df5["ts"] == first] if not df5.empty else df5
                if row.empty:
                    continue
                c = row.iloc[0]
                o, h, l = float(c["open"]), float(c["high"]), float(c["low"])
            sig = strategy.open_breakout_trigger(rng, o, h, l, ltp, tf=tf)
            if not sig:
                continue                     # opening candle not green / red in the break direction: no setup
            side, tick = sig["side"], self.universe[sym]["tick"]
            move = strategy.open_move(side, o, ltp)
            vol = float(v.get("volume") or 0)
            stop_pct = (strategy.planned_stop_pct(side, ltp, sig["stop_ref"], tick, config.OPEN_1M_MIN_STOP_PCT,
                                                  config.OPEN_1M_MAX_STOP_PCT) if one else
                        strategy.planned_stop_pct(side, ltp, sig["stop_ref"], tick, config.OPEN_BO_MIN_STOP_PCT))
            cands.append({"sym": sym, "sig": sig, "side": side, "move": move, "rng": rng, "ltp": ltp, "open": o,
                          "turnover": vol * ltp if vol else None, "range_pct": rng["pct"], "stop_pct": stop_pct,
                          "book": "1H BREAKOUT" if side == "LONG" else "1H BREAKDOWN",
                          "nums": self.bo_nums(side, rng, ltp, sig, tick, candle_open=o,
                                               candle_colour="green" if side == "LONG" else "red",
                                               move_pct=self.pct(move), gap_pct=self.pct(strategy.range_gap(side, rng, o)),
                                               range_pct=self.pct(rng["pct"]), turnover=round(vol * ltp) if vol else None)})
        band = [c for c in cands if strategy.in_move_band(c["move"])]
        log.info("%s check: %d of %d 1H ranges broken at the open, %d with the %s candle in the break direction, "
                 "%d with a first %s move of %.1f-%.1f%%%s; scan %.1f s", lbl, broken, len(self.ranges), len(cands), tf,
                 len(band), tf, config.OPEN_BO_MIN_MOVE_PCT * 100, config.OPEN_BO_MAX_MOVE_PCT * 100,
                 f", {no_ohlc} without quote OHLC (skipped)" if no_ohlc else "", time.time() - t_scan)
        for c in cands:
            if c not in band:
                log_signal(now, c["sym"], lbl, c["sig"]["detail"],
                           f"skipped: first {tf} move {c['move'] * 100:.2f}% outside "
                           f"{config.OPEN_BO_MIN_MOVE_PCT * 100:g}-{config.OPEN_BO_MAX_MOVE_PCT * 100:g}%")
                self.candidate(now, c["book"], c["sym"], c["side"], check, None, reason="outside move band", **c["nums"])
        late = False
        for book in ("1H BREAKOUT", "1H BREAKDOWN"):
            ranked = []
            for c in (c for c in band if c["book"] == book):
                est = self.margin_estimate(c["sym"], c["ltp"])
                c["nums"]["margin_est"] = round(est) if est else None
                if est and est > self.trader.balance(book):
                    reason = f"1 lot needs ₹{est:,.0f} > balance"
                    log_signal(now, c["sym"], lbl, c["sig"]["detail"], f"skipped: {reason} (estimate)")
                    self.candidate(now, book, c["sym"], c["side"], check, None, reason=reason, **c["nums"])
                else:
                    ranked.append(c)
            ranked = strategy.rank_open(ranked)
            for c in ranked:
                c["n"] = len(ranked)
            if ranked:
                log.info("%s %s ranking: %s", lbl, book, ", ".join(
                    f"{c['rank']}. {c['sym'].replace('NSE:', '')} ({c['liq_half']}, range {c['range_pct'] * 100:.2f}%, "
                    f"stop {c['stop_pct'] * 100:.2f}%)" for c in ranked))
            taken, standby = False, []
            for c in ranked:
                self.tick()
                sym, n = c["sym"], len(ranked)
                c["nums"].update(liq_half=c["liq_half"])
                if taken or not self.trader.can_enter(book):
                    standby.append(c)
                    self.candidate(now, book, sym, c["side"], check, c["rank"], standby="listed",
                                   reason="ranked lower" if taken else "book busy", **c["nums"])
                    continue
                if late or now_ist().time() >= end:
                    past = f"check ran past {end.strftime('%H:%M:%S')}"
                    if not late:
                        log_signal(now_ist(), sym, lbl, past, f"stopped: first {tf} candle closed")
                    late = True
                    standby.append(c)
                    self.candidate(now, book, sym, c["side"], check, c["rank"], standby="listed", reason=past,
                                   **c["nums"])
                    continue
                res = self.try_enter(now_ist(), sym, c["sig"], book, c["sig"]["detail"] + f"; first {tf} move "
                                     f"{c['move'] * 100:.2f}% | {self.rank_text(c, n)}")
                self.candidate(now, book, sym, c["side"], check, c["rank"], res, **c["nums"])
                taken = bool(res.get("taken"))
                if taken:
                    log.info("%s %s entry %s at %s (check started %s)", lbl, book, sym, now_ist().strftime("%H:%M:%S.%f")[:12],
                             now.strftime("%H:%M:%S"))
            if standby:
                self.standby[book] = standby
                log.info("%s %s standby until %s: %s", lbl, book, config.OPEN_BO_STANDBY_UNTIL.strftime("%H:%M"),
                         ", ".join(c["sym"].replace("NSE:", "") for c in standby))

    @staticmethod
    def rank_text(c, n):
        return (f"rank {c['rank']}/{n} ({c['liq_half']} liquid half) | 1H range {c['range_pct'] * 100:.2f}% | "
                f"planned stop {c['stop_pct'] * 100:.2f}%")

    def check_standby(self, now):
        """09:19:30-OPEN_BO_STANDBY_UNTIL: a book with a standby list that is free again (any exit) takes the next
        candidate in rank order that still passes strategy.standby_check and fits 1 lot of margin; the others are
        dropped (STANDBY_DROP + candidates.csv row). At OPEN_BO_STANDBY_UNTIL the lists are cleared."""
        if not self.standby:
            return
        if now.time() >= config.OPEN_BO_STANDBY_UNTIL:
            left = sum(len(v) for v in self.standby.values())
            log.info("%s standby: list cleared at %s (%d left)", self.open_label, config.OPEN_BO_STANDBY_UNTIL.strftime("%H:%M"), left)
            self.standby = {}
            return
        check = f"{self.open_label} STANDBY"
        for book in list(self.standby):
            if not self.standby.get(book) or not self.trader.can_enter(book):
                continue
            lst = self.standby[book]
            quotes = self.client.quotes([c["sym"] for c in lst])
            while lst and self.trader.can_enter(book):
                c = lst.pop(0)
                self.tick()
                sym, side, sig = c["sym"], c["side"], c["sig"]
                v = quotes.get(sym) or {}
                ltp = float(v.get("lp") or 0)
                lo, hi = float(v.get("low_price") or 0) or None, float(v.get("high_price") or 0) or None
                ok, reason = strategy.standby_check(side, c["rng"], sig["stop_ref"], c["ltp"], c["open"], ltp, lo, hi)
                nums = dict(c["nums"], ltp=ltp or None, move_pct=self.pct(strategy.open_move(side, c["open"], ltp)),
                            beyond_pct=self.pct(strategy.beyond_range(side, c["rng"], ltp)) if ltp else None)
                if ok:
                    try:
                        fut = self.universe[sym]["future"]
                        per_lot = self.client.margin(fut, self.universe[sym]["lot"], side)
                        if per_lot > self.trader.balance(book):
                            ok, reason = False, "margin"
                    except Exception as e:
                        ok, reason = False, f"margin (lookup failed: {e})"[:80]
                if not ok:
                    log_signal(now, sym, "STANDBY_DROP", f"{book} rank {c['rank']} | LTP {ltp:g} ({self.open_at} {c['ltp']:g}), "
                               f"stop level {sig['stop_ref']:g}", f"dropped: {reason}")
                    self.candidate(now, book, sym, side, check, c["rank"], reason=reason,
                                   standby=f"dropped: {reason}", **nums)
                    continue
                sig = dict(sig, standby=True)
                res = self.try_enter(now, sym, sig, book, sig["detail"] + f" | {self.open_label} STANDBY "
                                     f"{self.rank_text(c, c['n'])} | LTP {ltp:g} vs {self.open_at} {c['ltp']:g}")
                self.candidate(now, book, sym, side, check, c["rank"], res,
                               standby="taken" if res.get("taken") else f"dropped: {res.get('reason')}", **nums)
            if not lst:
                self.standby.pop(book, None)

    # ---------------- 1-lot margins (for the 09:19:30 ranking) ----------------
    def load_margins(self):
        try:
            return json.loads(margins_file().read_text())
        except Exception:
            return {}

    def prefetch_margins(self, now, syms, deadline=None):
        """1-lot margin of each symbol's future + the price it was fetched at -> margins_file(). Stops at `deadline`."""
        if not syms:
            return
        prices = self.client.ltp([self.universe[s]["future"] for s in syms if s in self.universe])
        n = 0
        for i, sym in enumerate(syms):
            if deadline and now_ist() >= deadline:
                log.info("margin prefetch: stopped at the deadline after %d of %d", n, len(syms))
                break
            if i % 10 == 0:
                self.tick()
            info = self.universe.get(sym)
            px = prices.get(info["future"]) if info else None
            if not px:
                continue
            try:
                m = self.client.margin(info["future"], info["lot"], "LONG")
            except Exception as e:
                log.warning("margin prefetch %s: %s", sym, e)
                continue
            self.lot_margins[info["future"]] = {"margin": m, "price": px, "at": now_ist().isoformat(timespec="seconds")}
            n += 1
        try:
            f = margins_file()
            tmp = f.with_name(f.name + ".tmp")
            tmp.write_text(json.dumps(self.lot_margins))
            os.replace(tmp, f)
        except Exception as e:
            log.warning("margin prefetch save: %s", e)
        log.info("margin prefetch: %d of %d 1-lot margins", n, len(syms))

    def stale_margins(self, now):
        """Range symbols without a usable 1-lot margin prefetch (missing, or older than MARGIN_PREFETCH_MAX_AGE_H)."""
        out = []
        for sym in self.ranges:
            info = self.universe.get(sym)
            e = self.lot_margins.get(info["future"]) if info else None
            try:
                fresh = e and (now - datetime.fromisoformat(e["at"])) < timedelta(hours=config.MARGIN_PREFETCH_MAX_AGE_H)
            except Exception:
                fresh = False
            if info and not fresh:
                out.append(sym)
        return out

    def margin_estimate(self, sym, ltp):
        """Prefetched 1-lot margin scaled by LTP / the price at prefetch; None if not prefetched."""
        info = self.universe.get(sym)
        e = self.lot_margins.get(info["future"]) if info else None
        if not e or not e.get("price") or not ltp:
            return None
        return e["margin"] * ltp / e["price"]

    def exec_sleep(self, seconds):
        """Between entry child orders: keep handling commands and open positions."""
        end = time.time() + seconds
        self.tick()
        left = end - time.time()
        if left > 0:
            time.sleep(left)

    def try_enter(self, now, sym, sig, strat, setup):
        """Returns {"taken", "reason" (short, for candidates.csv), "size", "stop_used", "stop_pct", "entry_check",
        + the execution fields}. Size: margin lots, then the liquidity cap (LIQ_CAP_PCT_OF_DEPTH of the top-5
        depth on our side); entry: capped IOC children on the future (execution.run_entry; paper = simulated on the
        live depth); the levels are then rebuilt on the actual average fill and filled quantity."""
        info, side = self.universe[sym], sig["side"]
        one = bool(sig.get("open_1m"))               # 09:15:50 OPEN 1M (15 Dec 2026)
        opening = bool(sig.get("open_5m") or one)    # opening entries: 09:19:30 OPEN 5m or 09:15:50 OPEN 1M
        olbl = "OPEN 1M" if one else "OPEN 5m"
        kind = f"TRIGGER {strat}" + (f" {olbl} STANDBY" if sig.get("standby") else f" {olbl}" if opening else "")
        res = {"taken": False, "reason": ""}

        def skip(reason, action):
            log_signal(now, sym, kind, setup, action)
            res["reason"] = reason
            return res
        fut = info["future"]
        try:
            fbook = self.client.depth(fut)             # the future's 5-level depth at signal time
            dbook = fbook if sym == fut else self.client.depth(sym)
        except Exception as e:
            return skip("order book (lookup failed)", f"skipped: depth lookup failed ({e})")
        ok, share = strategy.imbalance_ok(side, dbook["totalbuyqty"], dbook["totalsellqty"])
        book = f"{'bids' if side == 'LONG' else 'asks'} {share * 100:.0f}% of book"
        if config.IMBALANCE_FILTER and not ok:
            return skip("order book", f"skipped: order book against it ({book})")
        setup = f"{setup} | {book}"
        if not self.trader.paper and self.trader.future_held_elsewhere(fut, strat):
            return skip("held by another book", f"skipped: {fut} already held by another strategy (live mode)")
        balance = self.trader.balance(strat)   # this strategy's own capital
        try:
            per_lot = self.client.margin(fut, info["lot"], side)
            lots = strategy.lots_for(balance, per_lot, config.MAX_LOTS)
            margin = 0.0
            while lots > 0:  # confirm the full order's margin fits; step down a lot if it doesn't
                margin = self.client.margin(fut, info["lot"] * lots, side) if lots > 1 else per_lot
                if margin <= balance:
                    break
                lots -= 1
        except Exception as e:
            return skip("margin (lookup failed)", f"skipped: margin lookup failed ({e})")
        if lots < 1:
            return skip("margin", f"skipped: 1 lot needs ₹{per_lot:,.0f} > balance")
        lot = info["lot"]
        wanted = lots * lot                            # margin size, before the liquidity cap
        levels_ours = fbook["asks"] if side == "LONG" else fbook["bids"]
        capped, max_qty, depth5 = execution.liquidity_cap(lots * lot, lot, levels_ours, config.LIQ_CAP_PCT_OF_DEPTH)
        res.update(size=lots, depth5_qty=depth5, liq_cap_qty=max_qty, liq_capped="yes" if capped < lots * lot else "no")
        if capped < lot:
            return skip("too little liquidity", f"skipped: too little liquidity: {config.LIQ_CAP_PCT_OF_DEPTH:.0%} of the "
                                                f"top-5 {'asks' if side == 'LONG' else 'bids'} ({depth5:g}) < 1 lot ({lot})")
        if capped < lots * lot:
            setup = f"{setup} | liquidity cap {lots} -> {capped // lot} lot(s) (top-5 depth {depth5:g})"
            lots = int(capped // lot)
        res["size"] = lots
        qty = lot * lots
        setup = f"{lots} lot(s) | {setup}"
        q = self.client.ltp([sym, fut])
        ltp, fut_ltp = q.get(sym), q.get(fut)   # spot builds the levels; future is what we buy/sell
        if not fut_ltp:
            return skip("no price", f"skipped: no price for {fut}")
        if sig.get("entry_below") and ltp:
            ok = ltp < sig["entry_below"]
            res["entry_check"] = f"{ltp:g} {'<' if ok else '>='} open {sig['entry_below']:g}"
            if not ok:
                return skip("entry check", f"skipped: price {ltp} not below the red candle's body high {sig['entry_below']}")
        if sig.get("entry_above") and ltp:
            ok = ltp > sig["entry_above"]
            res["entry_check"] = f"{ltp:g} {'>' if ok else '<='} open {sig['entry_above']:g}"
            if not ok:
                return skip("entry check", f"skipped: price {ltp} not above the green candle's body low {sig['entry_above']}")
        trail, gap = False, None
        try:   # trend-day check: today's open vs the day's high (short) / low (long) so far
            if opening:
                raise StopIteration                    # opening entries always trail: no history call (saves time)
            d5 = self.client.history(sym, config.SHORT_TF, days=1)
            d5 = d5[d5["ts"].dt.date == now.date()] if not d5.empty else d5
            if not d5.empty and ltp:
                trail, gap = strategy.open_at_extreme(side, float(d5["open"].iloc[0]),
                                                      max(float(d5["high"].max()), ltp), min(float(d5["low"].min()), ltp))
        except StopIteration:
            pass
        except Exception as e:
            log.warning("open/extreme check %s: %s", sym, e)
        if (config.RSI_ALWAYS_TRAIL and strat.startswith("2H RSI")) or opening:
            trail, gap = True, None
            setup = f"{setup} | trailing, no target"
        if gap is not None:
            setup = (f"{setup} | open {'≈ high' if side == 'SHORT' else '≈ low'} ({gap * 100:.2f}%) → trailing, no target"
                     if trail else f"{setup} | open vs day {'high' if side == 'SHORT' else 'low'} {gap * 100:.2f}% → 2R target")
        max_loss = config.MAX_LOSS_PCT * balance
        min_stop = config.OPEN_1M_MIN_STOP_PCT if one else config.OPEN_BO_MIN_STOP_PCT if opening else \
            config.SHORT_MIN_STOP_PCT if strat == "2H RSI SHORT" else config.LONG_MIN_STOP_PCT if strat == "2H RSI LONG" else 0.0
        max_stop = config.OPEN_1M_MAX_STOP_PCT if one else \
            config.BREAKOUT_MAX_STOP_PCT if strat in ("1H BREAKOUT", "1H BREAKDOWN") and not opening else None
        lv = strategy.levels(side, ltp, sig["stop_ref"], max_loss, qty, info["tick"], trail, min_stop, max_stop) \
            if ltp else None
        if not lv:
            return skip("price past stop", f"skipped: price {ltp} already past stop level")
        # ---- capped IOC entry on the future ----
        venue = (execution.PaperVenue(lambda: (lambda d: (d["bids"], d["asks"]))(self.client.depth(fut)))
                 if self.trader.paper else FyersLiveVenue(self.client, fut))
        ex = execution.run_entry(venue, side, qty, lot, info["fut_tick"], config.ENTRY_SLIP_CAP_PCT,
                                 (fbook["bids"], fbook["asks"]), sleep=self.exec_sleep,
                                 max_children=config.ENTRY_MAX_CHILDREN)
        filled, avg = int(round(ex["filled"])), ex["avg"]
        res.update(entry_ref=ex["ref"], entry_cap=ex["cap"], entry_children=ex["children"], qty_intended=qty,
                   qty_filled=filled)
        if filled < lot or not avg:
            return skip("no fill within cap", f"skipped: no fill within cap (ref {ex['ref']}, cap {ex['cap']}, "
                                              f"{ex['children']} IOC child order(s))")
        pct, money = execution.slippage("BUY" if side == "LONG" else "SELL", ex["ref"], avg, filled)
        res.update(entry_avg=round(avg, 4), entry_slip_pct=round(pct, 4), entry_slip_money=round(money, 2),
                   size=filled // lot)
        fill = {"entry_ref": ex["ref"], "entry_avg": round(avg, 4), "entry_slip_pct": round(pct, 4),
                "entry_slip_inr": round(money, 2), "entry_children": ex["children"], "qty_intended": qty,
                "qty_filled": filled, "liq_capped": res["liq_capped"], "qty_wanted": wanted}
        spr, spr_pct = execution.spread((fbook["bids"], fbook["asks"]))   # the cost of crossing it (26 Nov 2026)
        if spr is not None:
            fill.update(entry_spread=round(spr, 4), entry_spread_pct=round(spr_pct, 4))
        exec_txt = (f"fill {filled}/{qty} @ {avg:.2f} (ref {ex['ref']}, cap {ex['cap']}, {ex['children']} IOC, "
                    f"slippage {pct:+.3f}% = ₹{money:,.0f})")
        setup = f"{setup} | {exec_txt}"
        qty = filled
        if sym == fut:   # FUTURES mode: the levels are rebuilt on the actual average fill and filled quantity
            ltp = avg
            lv = strategy.levels(side, avg, sig["stop_ref"], max_loss, qty, info["tick"], trail, min_stop, max_stop)
            if not lv:
                if not self.trader.paper:
                    self.trader.client.place_order(fut, qty, -1 if side == "LONG" else 1, 2)
                    self.tg.send(f"⚠️ {fut}: filled {qty} @ {avg:.2f}, already past the stop: closed at market.")
                return skip("fill past stop", f"skipped: average fill {avg:.2f} already past the stop level")
        res.update(stop_used=lv["stop"], stop_pct=abs(lv["stop"] - ltp) / ltp * 100, stop_basis=lv["stop_basis"])
        candle_stop = sig["stop_ref"] + (info["tick"] if side == "SHORT" else -info["tick"])
        cs_txt = f"{candle_stop:g} ({abs(candle_stop - ltp) / ltp * 100:.2f}%)"
        basis = lv["stop_basis"]
        if opening and basis != "candle":
            what = (f"widened to {basis[4:]}" if basis.startswith("min ") else
                    f"capped at {basis[:-4]}" if basis.endswith(" cap") else "capped at 10% capital")
            setup = f"{setup} | {'1m' if one else '5m'} stop {cs_txt} {what} -> SL {lv['stop']}"
            log.info("%s %s: %s", olbl, sym, setup.rsplit(" | ", 1)[-1])
        elif max_stop and basis == strategy.pct_label(max_stop) + " cap":
            setup = f"{setup} | range stop {cs_txt} capped at {strategy.pct_label(max_stop)} -> SL {lv['stop']}"
        log_signal(now, sym, kind, setup, f"ENTER {fut} @ {avg:.2f} | {config.PRICE_LABEL.lower()} {ltp:g} SL {lv['stop']} "
                                          f"TP {lv['target'] if lv['target'] is not None else 'trail'}")
        try:
            self.trader.open(strat, sym, fut, side, qty, ltp, avg, lv, margin, setup, info["fut_tick"], fill=fill,
                             lot=lot)
            res["taken"] = True
        except Exception as e:
            self.tg.send(f"⚠️ Entry failed on {sym}: {e}")
            res["reason"] = f"entry failed: {str(e)[:80]}"
        return res

    def books_line(self):
        """Login / start message: the live book count (retired alert-only books left out) plus the new books."""
        live = [b for b in BOOKS if not self.trader.retired(b)]
        parts = [f"{len(live)} futures books × ₹{config.STARTING_CAPITAL:,.0f}"]
        if self.nb:
            parts.append(f"{len(nsebooks.BOOKS)} new NSE books")
        if self.straddle:
            parts.append("NIFTY STRADDLE")
        return " + ".join(parts)

    # ---------------- main loop ----------------
    def run(self):
        self.tg.send(f"🤖 Fyers bot started — {'PAPER' if self.trader.paper else '⚠️ LIVE'} mode, "
                     + self.books_line() + ", "
                     + (f"scanning and trading the futures of {config.UNIVERSE} F&O "
                        f"stocks only, index futures excluded (signals on the future's price)."
                        if config.SIGNAL_SOURCE == "FUTURES" else
                        f"scanning spot of {config.UNIVERSE} F&O stocks, trading their futures."))
        while True:
            try:
                self.step()
            except AuthError as e:
                self.tg.send(f"🔑 Fyers session expired ({e}).")
                self.prompt_login()
            except Exception:
                log.error(traceback.format_exc())
                self.tg.send("⚠️ Error in bot loop (see bot.log). Retrying in 30s.")
                time.sleep(30)
            time.sleep(1)

    def step(self):
        now = now_ist()
        today, t = now.date(), now.time()
        for m in self.tg.messages():
            self.handle_command(m)

        if not self.client.token_valid():
            # weekdays only; for a special weekend session, send /login yourself
            if today.weekday() < 5 and self.login_prompted != today and \
                    (t >= config.LOGIN_PROMPT_TIME or self.login_prompted is None):
                self.prompt_login()
            return

        if self.universe_day != today:
            self.universe = self.client.load_universe(today)
            self.universe_day = today
            self.trader.new_day(today)
            self.next_arm_refresh = None
            log.info("universe loaded: %d symbols (signals on %s)", len(self.universe), config.PRICE_LABEL.lower())
            if not getattr(self, "index_logged", False):          # 4 Dec 2026: once per start
                self.index_logged = True
                found = list(fyers_client.EXCLUDED)
                log.info("index futures excluded from every book (EXCLUDE_INDEX_FUTURES %s + every index-type "
                         "future): %s", ",".join(config.EXCLUDE_INDEX_FUTURES), ", ".join(found) or "none this month")
                self.tg.send(f"Index futures excluded (stock futures only): {', '.join(found) or 'none'}. "
                             f"{len(self.universe)} stock futures in the universe.")

        self.tick()

        # paper: limit exits on every open position from 15:10 (what is left goes at market at 15:15)
        if config.SQUARE_OFF_LIMIT <= t < config.SQUARE_OFF and self.trader.positions() and \
                time.time() - self.last_square_try >= 5:
            self.last_square_try = time.time()
            self.trader.square_off_limits()

        # square off at 15:15; keeps retrying every 5s if a live exit order fails
        if t >= config.SQUARE_OFF and self.trader.positions() and time.time() - self.last_square_try >= 5:
            self.last_square_try = time.time()
            self.trader.square_off()

        # 15 Dec 2026, OPEN 1M: the 1H ranges and 1-lot margins must be ready before 09:15:50 (a bot started overnight
        # has none), and the 09:15:50 check runs before the first 5m candle exists (its own live check: quote dates)
        if config.OPEN_MODE == "1m" and today.weekday() < 5:
            if config.PREOPEN_REFRESH_FROM <= t < config.MARKET_OPEN and not self.ranges and self.preopen_day != today:
                self.preopen_day = today
                log.info("pre-open: building the 1H ranges for the 09:15:50 OPEN 1M check")
                self.refresh_arms(now)
            if self.ranges and config.PREOPEN_REFRESH_FROM <= t < config.MARGIN_PREFETCH_BY_1M and \
                    self.margin_morning_day != today:
                self.margin_morning_day = today
                self.prefetch_margins(now, self.stale_margins(now),
                                      deadline=datetime.combine(today, config.MARGIN_PREFETCH_BY_1M, now.tzinfo))
            if self.open_bo_day != today and t >= config.OPEN_1M_CHECK:
                self.open_bo_day = today              # once a day, even if it fails
                if t < config.OPEN_1M_END:
                    if self.trader.can_enter("1H BREAKOUT") or self.trader.can_enter("1H BREAKDOWN"):
                        self.check_open_breakouts(now, tf="1m")
                else:
                    log.info("OPEN 1M check skipped: first reached at %s, after the first 1m candle",
                             t.strftime("%H:%M:%S"))
            if self.standby:
                self.check_standby(now)

        if not self.is_market_live(now):
            return

        # futures 1H ranges / arms: every hour as before, or (BO_OPENING_ONLY, 15 Dec 2026) only for the opening check:
        # before the open and after the close (the intraday ones fed the minute-12 entries, now alerts on spot)
        fut_refresh = not config.BO_OPENING_ONLY or not self.ranges or t < config.MARKET_OPEN or \
            t >= config.MARKET_CLOSE
        if fut_refresh and (self.next_arm_refresh is None or now >= self.next_arm_refresh):
            self.refresh_arms(now)
        if self.spot and config.ALERTS_ENABLED:
            self.spot.step(now)
        if self.straddle:
            self.straddle.step(now)
        if self.nb:
            self.nb.step(now)

        # 1-lot margins for the 09:19:30 ranking: after the evening refresh (tomorrow's opening ranges), or in the
        # morning before 09:19:15 for any range without a recent one
        if self.ranges and t >= config.MARKET_CLOSE and self.margin_evening_day != today and \
                self.next_arm_refresh and self.next_arm_refresh.date() > today:
            self.margin_evening_day = today
            self.prefetch_margins(now, list(self.ranges))
        if self.ranges and t < MARGIN_PREFETCH_BY and self.margin_morning_day != today:
            self.margin_morning_day = today
            self.prefetch_margins(now, self.stale_margins(now),
                                  deadline=now.replace(hour=9, minute=19, second=15, microsecond=0))

        in_window = config.ENTRY_START <= t < config.ENTRY_CUTOFF
        b5, b15 = floor_to(now, 5), floor_to(now, 15)
        if b5 != self.last5 and now >= b5 + timedelta(seconds=8):
            self.last5 = b5
            if in_window and (self.trader.can_enter("2H RSI SHORT") or (self.alerts_on() and not self.spot)):
                self.check_triggers(now, "SHORT")
        if b15 != self.last15 and now >= b15 + timedelta(seconds=8):
            self.last15 = b15
            if in_window and (self.trader.can_enter("2H RSI LONG") or (self.alerts_on() and not self.spot)):
                self.check_triggers(now, "LONG")

        if config.OPEN_MODE != "1m" and self.open_bo_day != today and t >= config.BREAKOUT_OPEN_CHECK:
            self.open_bo_day = today                  # once a day, even if it fails
            if t < OPEN_CANDLE_END:
                if self.trader.can_enter("1H BREAKOUT") or self.trader.can_enter("1H BREAKDOWN"):
                    self.check_open_breakouts(now)
            else:
                log.info("OPEN 5m check skipped: first reached at %s, after the first 5m candle", t.strftime("%H:%M:%S"))

        if self.standby and config.OPEN_MODE != "1m":
            self.check_standby(now)

        bo_time = b15 + timedelta(minutes=config.BREAKOUT_CHECK_MINUTE)
        if b15 != self.last_bo and bo_time <= now < b15 + timedelta(minutes=15):
            self.last_bo = b15
            paper = not config.BO_OPENING_ONLY and (self.trader.can_enter("1H BREAKOUT") or
                                                    self.trader.can_enter("1H BREAKDOWN"))
            if in_window and (paper or (self.alerts_on() and not self.spot)):
                self.check_breakouts(now, b15)

        if t >= config.MARKET_CLOSE and self.summary_sent != today:
            self.summary_sent = today
            self.tg.send(f"📊 Day summary {today}\n" + self.trader.report(day=today) +
                         f"\n\n📈 Since {self.trader.state['books_since'][:10]}\n" + self.trader.report()
                         + (f"\n\nNew books (since {self.nb.st['since'][:10]})\n" + self.nb.report() if self.nb else ""))


if __name__ == "__main__":
    Bot().run()

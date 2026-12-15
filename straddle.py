"""NIFTY STRADDLE paper book (15 Dec 2026). PAPER ONLY: no orders are ever sent; fills are simulated on the live
option order book. Rules and settings: config.STRADDLE_*; backtest trading-lab/scripts/nifty_options_combined.py.

Day plan (trading days = weekdays not in config.NSE_HOLIDAYS):
  days to expiry (dte) = trading days after today up to and including the current NIFTY weekly expiry (symbol master)
  dte <= 1  -> Rule A: 09:20, strike = 09:15-09:20 5m close rounded to 50, sell ATM CE + PE, leg stops +50%
  otherwise -> Rule B: first 5m candle ending 10:00-13:30 with a 0.5% move from the 09:15 open and the last 12
               candles' range <= 0.25% of the close: sell the ATM CE + PE at that close, leg stops +30%
  each leg: bought back when its LTP reaches its stop (checked every 3 s); the rest at 15:15
Size: lots = floor(balance / margin of a 1-lot short straddle) (Fyers span calculator). Fills: sells walk the bids,
buy-backs walk the asks (top 5; what they can't hold is priced at the last level). Charges: config.OPT_*.
Safety: equity 20% below the start -> close all, pause (/straddleresume); no option symbol / no depth / stale index
candles -> skip the day (logged); no leg price for 60 s -> Telegram.
Files (data/): straddle_state.json (book + today + open legs, read by mintoro-api), straddle_trades.csv (one row per
leg), straddle_decisions.csv (one row per day). The entry also goes to the alerts (strategy "NIFTY STRADDLE")."""
import csv
import json
import logging
import math
import os
import time
from datetime import datetime, timedelta

import requests

import config
from fyers_client import IST, SYMBOL_MASTER_URL, AuthError, now_ist

log = logging.getLogger("straddle")
BOOK = "NIFTY STRADDLE"


def _state():
    return config.DATA_DIR / "straddle_state.json"


def _trades():
    return config.DATA_DIR / "straddle_trades.csv"


def _decisions():
    return config.DATA_DIR / "straddle_decisions.csv"


TRADE_COLS = ["date", "rule", "dte", "expiry", "strike", "type", "symbol", "lots", "qty", "entry_time", "entry_ltp",
              "entry_bid", "entry_ask", "entry_fill", "entry_slip_pct", "entry_spread_pct", "wide_spread", "stop",
              "exit_time", "exit_ltp", "exit_bid", "exit_ask", "exit_fill", "exit_slip_pct", "exit_reason", "gross",
              "brokerage", "stt", "exch", "sebi", "stamp", "gst", "charges", "net", "balance"]
DECISION_COLS = ["date", "rule", "dte", "expiry", "time", "status", "reason", "index_open", "index_close",
                 "move_pct", "range60_pct", "strike", "ce", "pe", "margin_per_lot", "lots", "balance"]


# ---------------- pure helpers (tested) ----------------
def trading_day(d):
    return d.weekday() < 5 and d.isoformat() not in config.NSE_HOLIDAYS


def days_to_expiry(today, expiry):
    """Trading days after today up to and including the expiry (0 = expiry day, 1 = the trading day before)."""
    n, d = 0, today
    while d < expiry:
        d += timedelta(days=1)
        n += trading_day(d)
    return n


def atm(price, step=None):
    step = step or config.STRADDLE_STEP
    return int(round(price / step) * step)


def rule_b_trigger(candles, i):
    """candles: today's 5m index candles [{"open","high","low","close"}] in time order, i = the just-closed one.
    Returns (ok, move, range) - move / range as shares (move vs the 09:15 open, range of the last 12 candles)."""
    n = config.STRADDLE_B_CANDLES
    if i < n - 1:
        return False, None, None
    o, c = candles[0]["open"], candles[i]["close"]
    w = candles[i - n + 1:i + 1]
    move = abs(c / o - 1)
    rng = (max(x["high"] for x in w) - min(x["low"] for x in w)) / c
    return move >= config.STRADDLE_B_MOVE and rng <= config.STRADDLE_B_RANGE, move, rng


def walk(levels, qty):
    """Average fill of qty walking the levels [(price, qty)] best first; what they can't hold at the last level."""
    left, cost = qty, 0.0
    for px, q in levels:
        take = min(left, q)
        cost += take * px
        left -= take
        if left <= 0:
            break
    if left > 0:
        cost += left * levels[-1][0]
    return cost / qty


def option_charges(entry_sell, exit_buy, qty):
    """One short leg, sold at entry_sell and bought back at exit_buy (premium per unit), qty units: 2 orders."""
    sell, buy = entry_sell * qty, exit_buy * qty
    t = sell + buy
    out = {"brokerage": round(config.OPT_BROKERAGE_PER_ORDER * 2, 2), "stt": round(config.OPT_STT_SELL_PCT * sell, 2),
           "exch": round(config.OPT_EXCH_TXN_PCT * t, 2), "sebi": round(config.OPT_SEBI_PER_CRORE * t / 1e7, 2),
           "stamp": round(config.OPT_STAMP_BUY_PCT * buy, 2)}
    out["gst"] = round(config.OPT_GST_PCT * (out["brokerage"] + out["exch"] + out["sebi"]), 2)
    out["charges"] = round(sum(out.values()), 2)
    return out


def tick_up(px, tick=0.05):
    return round(math.ceil(px / tick - 1e-9) * tick, 2)


# ---------------- the book ----------------
class Straddle:
    def __init__(self, bot):
        self.b = bot
        self.st = self._load()
        self.master_day, self.chain, self.expiry, self.lot = None, {}, None, None
        self.last_check, self.last_price_ok, self.no_price_alerted = 0.0, time.time(), False
        self.last_bar = None

    # ---------- state ----------
    def _load(self):
        try:
            st = json.loads(_state().read_text())
        except Exception:  # noqa: BLE001
            st = {}
        st.setdefault("balance", config.STRADDLE_CAPITAL)
        st.setdefault("start", config.STRADDLE_CAPITAL)
        st.setdefault("since", now_ist().isoformat(timespec="seconds"))
        st.setdefault("paused", False)
        st.setdefault("trades", 0)
        st.setdefault("wins", 0)
        st.setdefault("legs", [])
        st.setdefault("today", {})
        st.setdefault("equity", [])
        return st

    def save(self):
        tmp = _state().with_name(_state().name + ".tmp")
        tmp.write_text(json.dumps(self.st, indent=1, default=str))
        os.replace(tmp, _state())

    def open_legs(self):
        return [lg for lg in self.st["legs"] if not lg.get("exit_time")]

    def notify(self, text):
        try:
            self.b.tg.send(text)
        except Exception as e:  # noqa: BLE001
            log.warning("telegram: %s", e)

    # ---------- symbol master: the current weekly expiry's chain ----------
    def load_chain(self, today):
        """{(strike, "CE"|"PE"): symbol} of the nearest NIFTY expiry >= today, its date and the lot (streamed)."""
        if self.master_day == today and self.chain:
            return
        rows = {}
        with requests.get(SYMBOL_MASTER_URL, timeout=60, stream=True) as r:
            for line in r.iter_lines(decode_unicode=True):
                f = (line or "").split(",")
                if len(f) > 16 and f[13] == config.STRADDLE_UNDERLYING and f[16] in ("CE", "PE"):
                    exp = datetime.fromtimestamp(int(f[8]), IST).date()
                    if exp >= today:
                        rows.setdefault(exp, {})[(int(float(f[15])), f[16])] = (f[9], int(float(f[3])))
        if not rows:
            raise RuntimeError("no NIFTY options in the symbol master")
        self.expiry = min(rows)
        chain = rows[self.expiry]
        self.chain = {k: v[0] for k, v in chain.items()}
        self.lot = next(iter(chain.values()))[1]
        self.master_day = today
        log.info("NIFTY STRADDLE: expiry %s, %d options, lot %d", self.expiry, len(self.chain), self.lot)

    # ---------- the day ----------
    def new_day(self, today):
        t = self.st["today"]
        if t.get("date") == str(today):
            return t
        self.load_chain(today)
        dte = days_to_expiry(today, self.expiry)
        rule = "A" if dte <= config.STRADDLE_A_MAX_DTE else "B"
        self.st["today"] = {"date": str(today), "rule": rule, "dte": dte, "expiry": str(self.expiry),
                            "status": "paused" if self.st["paused"] else "waiting", "reason": "", "net": 0.0,
                            "logged": False}
        self.save()
        log.info("NIFTY STRADDLE %s: rule %s (%d trading day(s) to the %s expiry)", today, rule, dte, self.expiry)
        return self.st["today"]

    def decision(self, **kw):
        t = self.st["today"]
        row = {"date": t.get("date"), "rule": t.get("rule"), "dte": t.get("dte"), "expiry": t.get("expiry"),
               "time": now_ist().strftime("%H:%M:%S"), "balance": round(self.st["balance"], 2)}
        row.update(kw)
        new = not _decisions().exists()
        with _decisions().open("a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=DECISION_COLS, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow({k: ("" if v is None else v) for k, v in row.items()})
        t["logged"] = True

    def skip(self, reason, **kw):
        t = self.st["today"]
        t.update(status="skipped", reason=reason)
        self.decision(status="skipped", reason=reason, **kw)
        self.save()
        log.info("NIFTY STRADDLE skipped: %s", reason)

    def index_candles(self, now):
        """Today's completed 5m index candles (dicts, ts = start). Raises on a call failure."""
        df = self.b.client.history(config.STRADDLE_INDEX, 5, days=1)
        out = []
        for r in df.itertuples():
            ts = r.ts.to_pydatetime()
            if ts.date() == now.date() and ts + timedelta(minutes=5) <= now:
                out.append({"ts": ts, "open": float(r.open), "high": float(r.high), "low": float(r.low),
                            "close": float(r.close)})
        return out

    def step(self, now):
        """From the bot loop while the market is live (trading day)."""
        try:
            today, t = now.date(), now.time()
            if not trading_day(today):
                return
            day = self.new_day(today)
            self.monitor(now)
            if self.open_legs() and t >= config.STRADDLE_CLOSE:
                self.close_all("15:15")
            if day["status"] != "waiting" or self.st["paused"]:
                if day["status"] in ("waiting", "paused") and self.st["paused"]:
                    day.update(status="paused", reason="book paused (equity -20%); /straddleresume")
                return
            if day["rule"] == "A":
                self.rule_a(now)
            else:
                self.rule_b(now)
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("NIFTY STRADDLE step: %s", e)

    def rule_a(self, now):
        t = now.time()
        if t < config.STRADDLE_A_TIME:
            return
        if t > config.STRADDLE_A_LATEST:
            return self.skip(f"rule A: first reached at {t:%H:%M:%S}, after {config.STRADDLE_A_LATEST:%H:%M}")
        cs = self.index_candles(now)
        bar = [c for c in cs if c["ts"].strftime("%H:%M") == "09:15"]
        if not bar:
            if t >= (datetime.combine(now.date(), config.STRADDLE_A_TIME) + timedelta(seconds=40)).time():
                return self.skip("stale index data: no completed 09:15 5m candle by 09:20:40")
            return                                    # the candle may need a few seconds to show
        c = bar[0]
        self.enter(now, "A", atm(c["close"]), config.STRADDLE_A_STOP, index_open=c["open"], index_close=c["close"])

    def rule_b(self, now):
        t = now.time()
        b5 = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
        if b5 == self.last_bar or now < b5 + timedelta(seconds=3):
            return
        if b5.time() < config.STRADDLE_B_FROM:
            return
        if b5.time() > config.STRADDLE_B_TO:
            self.st["today"].update(status="done", reason="rule B: no trigger 10:00-13:30")
            self.decision(status="no trade", reason="rule B: no trigger 10:00-13:30")
            self.save()
            return
        self.last_bar = b5
        cs = self.index_candles(now)
        if not cs or cs[-1]["ts"] + timedelta(minutes=5) != b5:
            log.warning("NIFTY STRADDLE rule B %s: index candles not up to date (last %s)", b5.strftime("%H:%M"),
                        cs[-1]["ts"].strftime("%H:%M") if cs else None)
            return                                        # stale for this candle: try the next one
        ok, move, rng = rule_b_trigger(cs, len(cs) - 1)
        self.st["today"]["last_check"] = {"time": b5.strftime("%H:%M"), "move_pct": round((move or 0) * 100, 3),
                                          "range60_pct": round((rng or 0) * 100, 3)}
        if ok:
            self.enter(now, "B", atm(cs[-1]["close"]), config.STRADDLE_B_STOP, index_open=cs[0]["open"],
                       index_close=cs[-1]["close"], move_pct=round(move * 100, 3), range60_pct=round(rng * 100, 3))

    # ---------- entry ----------
    def enter(self, now, rule, strike, sl, **info):
        info = dict(info, strike=strike)
        ce, pe = self.chain.get((strike, "CE")), self.chain.get((strike, "PE"))
        info.update(ce=ce, pe=pe)
        if not ce or not pe:
            return self.skip(f"missing option symbol for strike {strike} ({self.expiry})", **info)
        try:
            per_lot = self.b.client.margin_basket([(ce, self.lot, "SHORT"), (pe, self.lot, "SHORT")])
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            return self.skip(f"margin lookup failed: {str(e)[:80]}", **info)
        lots = int(self.st["balance"] // per_lot) if per_lot > 0 else 0
        info.update(margin_per_lot=round(per_lot, 2), lots=lots)
        if lots < 1:
            return self.skip(f"insufficient margin: 1 lot needs Rs {per_lot:,.0f} > balance", **info)
        qty = lots * self.lot
        books = {}
        for sym in (ce, pe):
            try:
                d = self.b.client.depth(sym)
            except AuthError:
                raise
            except Exception as e:  # noqa: BLE001
                return self.skip(f"no depth for {sym}: {str(e)[:60]}", **info)
            if not d["bids"] or not d["asks"]:
                return self.skip(f"no depth for {sym} (empty book)", **info)
            books[sym] = d
        ltps = self.b.client.ltp([ce, pe])
        legs = []
        for typ, sym in (("CE", ce), ("PE", pe)):
            d, ltp = books[sym], ltps.get(sym)
            bid, ask = d["bids"][0][0], d["asks"][0][0]
            fill = round(walk(d["bids"], qty), 4)
            mid = (bid + ask) / 2
            spread = (ask - bid) / mid if mid else None
            legs.append({"type": typ, "symbol": sym, "strike": strike, "lots": lots, "qty": qty, "rule": rule,
                         "entry_time": now_ist().isoformat(timespec="seconds"), "entry_ltp": ltp, "entry_bid": bid,
                         "entry_ask": ask, "entry_fill": fill,
                         "entry_slip_pct": round((ltp - fill) / ltp * 100, 3) if ltp else None,
                         "entry_spread_pct": round(spread * 100, 3) if spread is not None else None,
                         "wide_spread": bool(spread is not None and spread > config.STRADDLE_WIDE_SPREAD),
                         "stop": tick_up(fill * (1 + sl)), "stop_pct": sl * 100, "ltp": ltp, "ltp_time": time.time()})
        self.st["legs"] = legs
        self.st["today"].update(status="in trade", reason=f"rule {rule} {strike} straddle", entry=legs[0]["entry_time"])
        self.decision(status="entered", reason=f"rule {rule}", **info)
        self.last_price_ok, self.no_price_alerted = time.time(), False
        self.save()
        prem = sum(lg["entry_fill"] for lg in legs)
        self.notify(
            f"📄 PAPER 🟣 NIFTY STRADDLE (rule {rule}) SELL {strike} CE + PE, expiry {self.expiry} "
            f"({self.st['today']['dte']} trading day(s) left)\n"
            + "\n".join(f"{lg['type']} {lg['symbol'].replace('NSE:', '')}: sold {lg['qty']} @ {lg['entry_fill']:.2f} "
                        f"(LTP {lg['entry_ltp']}, bid {lg['entry_bid']} / ask {lg['entry_ask']}, spread "
                        f"{lg['entry_spread_pct']}%{' ⚠️ WIDE' if lg['wide_spread'] else ''}) | stop {lg['stop']} "
                        f"(+{sl * 100:.0f}%)" for lg in legs)
            + f"\nPremium {prem:.2f} x {qty} = Rs {prem * qty:,.0f} | {lots} lot(s), margin Rs {per_lot * lots:,.0f} "
              f"(Rs {per_lot:,.0f}/lot) | book Rs {self.st['balance']:,.0f}"
            + (f"\nTrigger: move {info.get('move_pct')}% from the open, 60-min range {info.get('range60_pct')}%"
               if rule == "B" else ""))
        log.info("NIFTY STRADDLE ENTRY rule %s %s x%d: %s", rule, strike, qty,
                 ", ".join(f"{lg['type']} {lg['entry_fill']} stop {lg['stop']}" for lg in legs))
        self.add_alerts(now, legs, per_lot, rule)

    def add_alerts(self, now, legs, per_lot, rule):
        al = getattr(self.b, "alerts", None)
        if not al:
            return
        for lg in legs:
            try:
                al.add({"id": f"{now:%Y%m%d-%H%M%S}-NIFTY{lg['strike']}{lg['type']}-NS", "time": now, "bot": "nse",
                        "strategy": BOOK, "symbol": lg["symbol"], "side": "SHORT", "entry": lg["entry_fill"],
                        "stop": lg["stop"], "target": None, "stop_pct": lg["stop_pct"], "size": lg["lots"],
                        "size_note": f"{lg['lots']} lot(s) = {lg['qty']} qty · straddle margin ≈ Rs {per_lot * lg['lots']:,.0f}",
                        "valid_until": now + timedelta(minutes=config.ALERT_VALID_MIN), "valid_move_pct": 0,
                        "invalid_above": None, "invalid_below": None,
                        "watch_until": now.replace(hour=15, minute=30, second=0, microsecond=0), "rank": 1,
                        "detail": f"NIFTY STRADDLE rule {rule}: sell the {lg['strike']} CE + PE; leg stop "
                                  f"+{lg['stop_pct']:.0f}%, rest closed 15:15"})
            except Exception as e:  # noqa: BLE001
                log.warning("straddle alert: %s", e)

    # ---------- monitoring ----------
    def monitor(self, now=None):
        """Every STRADDLE_CHECK_S while legs are open (also called from the bot's tick during long scans)."""
        legs = self.open_legs()
        if not legs or time.time() - self.last_check < config.STRADDLE_CHECK_S:
            return
        self.last_check = time.time()
        try:
            px = self.b.client.ltp([lg["symbol"] for lg in legs])
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            px = {}
            log.warning("straddle prices: %s", e)
        got = False
        for lg in legs:
            p = px.get(lg["symbol"])
            if p:
                got = True
                lg["ltp"], lg["ltp_time"] = p, time.time()
                if p >= lg["stop"]:
                    self.exit_leg(lg, "stop")
        if got:
            self.last_price_ok, self.no_price_alerted = time.time(), False
        elif time.time() - self.last_price_ok > config.STRADDLE_NO_PRICE_ALERT_S and not self.no_price_alerted:
            self.no_price_alerted = True
            self.notify(f"⚠️ NIFTY STRADDLE: no option price for {config.STRADDLE_NO_PRICE_ALERT_S} s with "
                        f"{len(self.open_legs())} leg(s) open. Still retrying - check Fyers.")
        self.check_drawdown()
        self.save()

    def mtm(self):
        return sum((lg["entry_fill"] - (lg.get("ltp") or lg["entry_fill"])) * lg["qty"] for lg in self.open_legs())

    def check_drawdown(self):
        eq = self.st["balance"] + self.mtm()
        if not self.st["paused"] and eq <= self.st["start"] * (1 - config.STRADDLE_MAX_DD):
            self.close_all("max drawdown")
            self.st["paused"] = True
            self.st["today"].update(status="paused", reason="book equity -20%: paused until /straddleresume")
            self.save()
            self.notify(f"🛑 NIFTY STRADDLE: equity Rs {eq:,.0f} is {config.STRADDLE_MAX_DD:.0%} below the start "
                        f"(Rs {self.st['start']:,.0f}). Everything closed, book PAUSED. /straddleresume to resume.")

    # ---------- exits ----------
    def exit_leg(self, lg, reason):
        try:
            d = self.b.client.depth(lg["symbol"])
            asks = d["asks"] or ([(lg.get("ltp") or lg["entry_fill"], lg["qty"])])
            fill = round(walk(asks, lg["qty"]), 4)
            bid, ask = (d["bids"][0][0] if d["bids"] else None), asks[0][0]
        except AuthError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("straddle exit depth %s: %s (LTP used)", lg["symbol"], e)
            fill, bid, ask = lg.get("ltp") or lg["entry_fill"], None, None
        ltp = lg.get("ltp")
        ch = option_charges(lg["entry_fill"], fill, lg["qty"])
        gross = round((lg["entry_fill"] - fill) * lg["qty"], 2)
        net = round(gross - ch["charges"], 2)
        self.st["balance"] = round(self.st["balance"] + net, 2)
        lg.update(exit_time=now_ist().isoformat(timespec="seconds"), exit_ltp=ltp, exit_bid=bid, exit_ask=ask,
                  exit_fill=fill, exit_slip_pct=round((fill - ltp) / ltp * 100, 3) if ltp else None,
                  exit_reason=reason, gross=gross, net=net, balance=self.st["balance"], **ch)
        self.st["today"]["net"] = round(self.st["today"].get("net", 0.0) + net, 2)
        t = self.st["today"]
        new = not _trades().exists()
        with _trades().open("a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=TRADE_COLS, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow({**{k: ("" if v is None else v) for k, v in lg.items()}, "date": t.get("date"),
                        "dte": t.get("dte"), "expiry": t.get("expiry")})
        self.save()
        log.info("NIFTY STRADDLE EXIT %s %s @ %s (%s) net %.0f", lg["type"], lg["symbol"], fill, reason, net)
        if reason == "stop":
            self.notify(f"🛑 NIFTY STRADDLE {lg['type']} {lg['strike']} stop hit: bought back {lg['qty']} @ {fill:.2f} "
                        f"(sold {lg['entry_fill']:.2f}, stop {lg['stop']}) | leg net Rs {net:,.0f} (charges "
                        f"Rs {ch['charges']:,.0f}) | {len(self.open_legs())} leg(s) still open")
        if not self.open_legs():
            self.finish_trade()

    def close_all(self, reason):
        for lg in self.open_legs():
            self.exit_leg(lg, reason)

    def finish_trade(self):
        legs = [lg for lg in self.st["legs"] if lg.get("exit_time")]
        net = round(sum(lg.get("net") or 0 for lg in legs), 2)
        self.st["trades"] += 1
        self.st["wins"] += net > 0
        self.st["equity"].append({"time": now_ist().isoformat(timespec="seconds"), "balance": self.st["balance"],
                                  "pnl": net})
        t = self.st["today"]
        if t.get("status") == "in trade":
            t.update(status="done", reason=f"rule {t.get('rule')} straddle closed")
        self.save()
        self.notify(f"{'✅' if net > 0 else '❌'} NIFTY STRADDLE closed: "
                    + " | ".join(f"{lg['type']} {lg['exit_reason']} @ {lg['exit_fill']:.2f} (Rs {lg['net']:,.0f})"
                                 for lg in legs)
                    + f"\nDay net Rs {net:,.0f} | book Rs {self.st['balance']:,.0f} "
                      f"({(self.st['balance'] / self.st['start'] - 1) * 100:+.1f}% since start)")

    # ---------- commands ----------
    def resume(self):
        self.st["paused"] = False
        if self.st["today"].get("status") == "paused":
            self.st["today"].update(status="waiting", reason="")
        self.save()
        return f"NIFTY STRADDLE resumed (balance Rs {self.st['balance']:,.0f})."

    def status_text(self):
        t, legs = self.st["today"], self.open_legs()
        return (f"NIFTY STRADDLE: Rs {self.st['balance']:,.0f} ({(self.st['balance'] / self.st['start'] - 1) * 100:+.1f}%)"
                f"{' PAUSED' if self.st['paused'] else ''} | today: rule {t.get('rule')}, {t.get('dte')} day(s) to "
                f"{t.get('expiry')}, {t.get('status')} {t.get('reason') or ''}"
                + "".join(f"\n  {lg['type']} {lg['strike']} sold {lg['entry_fill']} stop {lg['stop']} LTP {lg.get('ltp')}"
                          for lg in legs))

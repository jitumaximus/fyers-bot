"""15 Dec 2026: honest charges + restatement, retired 2H RSI books, the 09:15:50 OPEN 1M entry, manual-trading alerts."""
import csv
import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import alerts  # noqa: E402
import bot  # noqa: E402
import config  # noqa: E402
import strategy  # noqa: E402
import trader  # noqa: E402
from test_candidates import NOW, Base, FakeTrader, make, q, rng  # noqa: E402

TT_TODAY = str(int(NOW.replace(hour=0, minute=0, second=0).timestamp()) - 19800)   # Fyers: 00:00 UTC of the day


class Charges(unittest.TestCase):
    def test_sample_long(self):
        # BLUESTARCO-like: long 325 @ 1764.70, out @ 1790.00
        c = trader.charges("LONG", 1764.70, 1790.00, 325)
        buy, sell = 1764.70 * 325, 1790.00 * 325            # 573,527.50 / 581,750.00
        self.assertEqual(c["brokerage"], 40.0)
        self.assertEqual(c["stt"], round(sell * 0.0005, 2))   # 290.88 (sell side only)
        self.assertEqual(c["exch"], round((buy + sell) * 0.0000173, 2))   # 19.99
        self.assertEqual(c["sebi"], round((buy + sell) * 10 / 1e7, 2))    # 1.16
        self.assertEqual(c["stamp"], round(buy * 0.00002, 2))             # 11.47 (buy side only)
        self.assertEqual(c["gst"], round(0.18 * (40 + c["exch"] + c["sebi"]), 2))
        self.assertEqual(c["total_charges"], round(sum(v for k, v in c.items() if k != "total_charges"), 2))
        self.assertEqual(c, {"brokerage": 40.0, "stt": 290.88, "exch": 19.99, "sebi": 1.16, "stamp": 11.47,
                             "gst": 11.01, "total_charges": 374.51})

    def test_short_legs_swap(self):
        # short: the entry is the sell leg (STT), the exit the buy leg (stamp)
        c = trader.charges("SHORT", 12881.0, 12800.0, 100)
        self.assertEqual(c["stt"], round(1288100 * 0.0005, 2))
        self.assertEqual(c["stamp"], round(1280000 * 0.00002, 2))


class Restate(unittest.TestCase):
    def test_balances_rebuilt_and_old_values_kept(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
        import restate_charges as rc
        d = Path(tempfile.mkdtemp())
        cols = trader.TRADE_COLS[:trader.TRADE_COLS.index("brokerage")]          # an old-layout file
        rows = [  # book, side, qty, entry, exit, gross, exit_time
            ("1H BREAKOUT", "LONG", 100, 1000.0, 1010.0, 1000.0, "2026-12-10T10:00:00+05:30"),
            ("1H BREAKOUT", "LONG", 100, 1000.0, 990.0, -1000.0, "2026-12-15T10:00:00+05:30"),
            ("2H RSI SHORT", "SHORT", 50, 2000.0, 1980.0, 1000.0, "2026-12-11T11:00:00+05:30"),
            ("2H RSI SHORT", "SHORT", 50, 2000.0, 1990.0, 500.0, "2026-11-01T11:00:00+05:30")]   # before books_since
        bal = {"1H BREAKOUT": 250000.0, "2H RSI SHORT": 250000.0}
        with (d / "trades.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            for b, side, qty, e, x, g, t in rows:
                if t >= "2026-11-06":
                    bal[b] += g - 150
                w.writerow({"mode": "PAPER", "strategy": b, "side": side, "qty": qty, "fut_entry": e, "fut_exit": x,
                            "gross_pnl": g, "costs": 150, "net_pnl": g - 150, "balance": bal[b], "exit_time": t})
        books = {b: {"balance": 250000.0, "day_start_balance": 250000.0, "day_trades": 0, "position": None}
                 for b in trader.BOOKS}
        books["1H BREAKOUT"].update(balance=249700.0, day_start_balance=250850.0,
                                    position={"future": "NSE:X", "qty": 1})
        books["2H RSI SHORT"].update(balance=250850.0, day_start_balance=250850.0)
        (d / "state.json").write_text(json.dumps({"books_since": "2026-11-06T15:21:04+05:30", "books": books}))
        out, _, table, st = rc.restate(d, today="2026-12-15")
        c1 = trader.charges("LONG", 1000.0, 1010.0, 100)["total_charges"]
        c2 = trader.charges("LONG", 1000.0, 990.0, 100)["total_charges"]
        c3 = trader.charges("SHORT", 2000.0, 1980.0, 50)["total_charges"]
        self.assertAlmostEqual(st["books"]["1H BREAKOUT"]["balance"], round(250000 + 1000 - c1 - 1000 - c2, 2))
        self.assertAlmostEqual(st["books"]["1H BREAKOUT"]["day_start_balance"], round(250000 + 1000 - c1, 2))
        self.assertEqual(st["books"]["1H BREAKOUT"]["position"], {"future": "NSE:X", "qty": 1})   # untouched
        self.assertAlmostEqual(st["books"]["2H RSI SHORT"]["balance"], round(250000 + 1000 - c3, 2))
        self.assertEqual(table["1H BREAKOUT"]["old_charges"], 300.0)
        r0 = out[0]
        self.assertEqual((r0["costs_old"], r0["net_pnl_old"]), ("150", "850.0"))
        self.assertEqual(float(r0["total_charges"]), c1)
        self.assertEqual(out[3]["costs"], "150")                      # before books_since: left as it was
        out2, _, table2, st2 = rc.restate(d, today="2026-12-15")       # in memory again: same result
        self.assertEqual(st2["books"]["1H BREAKOUT"]["balance"], st["books"]["1H BREAKOUT"]["balance"])


class Retired(unittest.TestCase):
    def test_retired_books_take_no_paper_trades(self):
        t = trader.Trader.__new__(trader.Trader)
        t.state = {"paused": False, "books": {b: {"balance": 1e5, "day_start_balance": 1e5, "position": None}
                                              for b in trader.BOOKS}}
        self.assertEqual(config.RETIRED_BOOKS, ("2H RSI LONG", "2H RSI SHORT"))
        self.assertFalse(t.can_enter("2H RSI LONG"))
        self.assertFalse(t.can_enter("2H RSI SHORT"))
        self.assertTrue(t.can_enter("1H BREAKOUT"))


class CaptureTrader(FakeTrader):
    def __init__(self, busy=()):
        super().__init__(busy)
        self.levels = {}

    def open(self, name, sym, *a, **k):
        super().open(name, sym, *a, **k)
        self.levels[sym] = a[5]          # lv


class Open1M(Base):
    def make1m(self, quotes, ranges, busy=()):
        bot.now_ist = lambda: NOW.replace(hour=9, minute=15, second=52)     # inside the first minute
        b = make(quotes, ranges)
        b.trader = CaptureTrader(busy)
        return b

    def test_scan_entry_levels_and_no_history(self):
        now = NOW.replace(hour=9, minute=15, second=50)
        ranges = {"A": rng(98, 100), "B": rng(98, 100), "D": rng(101, 103), "W": rng(98, 100)}
        quotes = {"A": dict(q(100, 100.9, 99.95, 100.8, 5000), tt=TT_TODAY),   # long +0.8%, 1m low 99.95: stop 0.85% -> 0.5% cap
                  "B": dict(q(100, 100.5, 100.0, 100.4, 9000), tt=TT_TODAY),   # long +0.4%, 1m low 100.0: stop 99.95 (0.45%)
                  "D": dict(q(100, 100.15, 99.0, 99.1, 500), tt=TT_TODAY),     # short -0.9%, 1m high 100.15: 1.11% -> 0.5% cap
                  "W": {"lp": 100.6, "tt": TT_TODAY}}                          # no OHLC in the quote: skipped, no history
        b = self.make1m(quotes, ranges)
        b.check_open_breakouts(now, tf="1m")
        self.assertEqual([c for c in b.client.calls if c[0] == "history"], [])
        self.assertEqual(b.trader.opened, [("1H BREAKOUT", "B"), ("1H BREAKDOWN", "D")])   # B: more liquid half first
        lvB, lvD = b.trader.levels["B"], b.trader.levels["D"]
        self.assertEqual((lvB["stop_basis"], lvB["stop"]), ("candle", 99.95))   # inside 0.15%-0.5%: the 1m low - 1 tick
        # the 0.15% floor: a fill price close to the 1m low (levels() is rebuilt on the fill)
        lv = strategy.levels("LONG", 100.05, 100.0, 1e9, 100, 0.05, True, 0.0015, 0.005)
        self.assertEqual((lv["stop_basis"], lv["stop"]), ("min 0.15%", 99.9))
        self.assertEqual((lvD["stop_basis"], lvD["target"], lvD["trail"]), ("0.5% cap", None, True))
        self.assertAlmostEqual(lvD["stop"], 99.55, places=2)           # 99.10 x 1.005 = 99.5955 -> toward entry 99.55
        self.assertEqual([c["sym"] for c in b.standby["1H BREAKOUT"]], ["A"])
        self.assertEqual((b.open_label, b.open_at), ("OPEN 1M", "09:15:50"))
        r = self.rows()
        self.assertEqual(r["B"]["check"], "OPEN 1M 09:15:50")
        self.assertEqual(r["A"]["check"], "OPEN 1M 09:15:50")
        self.assertNotIn("W", r)

    def test_not_dated_today_does_nothing(self):
        now = NOW.replace(hour=9, minute=15, second=50)
        b = self.make1m({"A": dict(q(100, 100.9, 99.95, 100.8, 5000), tt=str(int(TT_TODAY) - 86400))},
                        {"A": rng(98, 100)})
        b.check_open_breakouts(now, tf="1m")
        self.assertEqual(b.trader.opened, [])

    def test_trigger_text_and_planned_stop(self):
        s = strategy.open_breakout_trigger(rng(98, 100), 100, 100.9, 99.95, 100.8, tf="1m")
        self.assertTrue(s["open_1m"] and s["detail"].startswith("OPEN 1M BREAKOUT"))
        self.assertAlmostEqual(strategy.planned_stop_pct("LONG", 100.8, 99.95, 0.05, 0.0015, 0.005), 0.005)
        self.assertAlmostEqual(strategy.planned_stop_pct("LONG", 100.4, 100.3, 0.05, 0.0015, 0.005), 0.0015)


class AlertsTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.sent = []
        self.settings = self.d / "settings.json"
        self.al = alerts.Alerts(self.sent.append, self.d, "nse", self.settings, 8, short=lambda s: s.replace("NSE:", ""))

    def alert(self, i, side="LONG", target=105.0, t=None):
        t = t or NOW.replace(hour=10, minute=27, second=5)
        return {"id": f"a{i}", "time": t, "bot": "nse", "strategy": "1H BREAKOUT", "symbol": f"NSE:S{i}FUT",
                "side": side, "entry": 100.0, "stop": 99.0 if side == "LONG" else 101.0, "target": target,
                "stop_pct": 1.0, "size": 2, "size_note": "2 lot(s)", "valid_until": t + timedelta(minutes=15),
                "valid_move_pct": 0.3, "invalid_above": 100.3 if side == "LONG" else None,
                "invalid_below": 99.7 if side == "SHORT" else None, "watch_until": t.replace(hour=15, minute=30),
                "rank": i, "detail": "x"}

    def test_csv_group_and_status(self):
        for i in range(10):
            self.al.add(self.alert(i))
        self.assertIsNone(self.al.add(self.alert(3)))                   # duplicate id
        self.al.flush(force=True)
        self.assertEqual(len(self.sent), 1)                             # one grouped message for the minute
        self.assertIn("10 ALERTS", self.sent[0])
        self.assertIn("+2 more on the website", self.sent[0])
        self.assertEqual(self.sent[0].count("1H BREAKOUT ·"), 8)
        rows = list(csv.DictReader((self.d / "alerts.csv").open()))
        self.assertEqual((len(rows), list(rows[0])), (10, alerts.ALERT_COLS))
        t0 = NOW.replace(hour=10, minute=28).timestamp()
        self.al.track({"NSE:S0FUT": 98.9, "NSE:S1FUT": 105.2, "NSE:S2FUT": 100.4, "NSE:S3FUT": 100.1}, now=t0)
        st = json.loads((self.d / "alerts_status.json").read_text())
        self.assertEqual([st[f"a{i}"]["status"] for i in range(4)], ["stop", "target", "expired", "fresh"])
        self.al.track({"NSE:S3FUT": 100.1}, now=t0 + 20 * 60)            # 15 min over
        st = json.loads((self.d / "alerts_status.json").read_text())
        self.assertEqual(st["a3"]["status"], "expired")
        self.al.track({"NSE:S3FUT": 98.5}, now=t0 + 25 * 60)             # an expired alert still shows the outcome
        self.assertEqual(json.loads((self.d / "alerts_status.json").read_text())["a3"]["status"], "stop")

    def test_single_message_and_settings(self):
        self.al.add(self.alert(1, side="SHORT", target=None))
        self.al.flush(force=True)
        self.assertIn("🔔 ALERT 1H BREAKOUT · 🔴 SHORT S1FUT", self.sent[0])
        self.assertIn("no target", self.sent[0])
        self.assertIn("below 99.7", self.sent[0])
        self.assertIn("off", alerts.command(self.settings, "/alerts nse off"))
        self.assertEqual(alerts.settings(self.settings), {"nse": False, "crypto": True})
        self.al.add(self.alert(2))
        self.al.flush(force=True)
        self.assertEqual(len(self.sent), 1)                              # NSE off: recorded, not sent
        self.assertEqual(len(list(csv.DictReader((self.d / "alerts.csv").open()))), 2)
        alerts.command(self.settings, "/alerts on")
        self.assertEqual(alerts.settings(self.settings), {"nse": True, "crypto": True})


class BotAlerts(Base):
    def test_busy_book_still_alerts_minute12(self):
        import pandas as pd
        ts = pd.Timestamp(NOW.replace(hour=10, minute=15, second=0))
        ranges = {"A": dict(rng(98, 100), to="2026-11-26 09:15")}
        b = make({"A": q(99.5, 100.9, 99.4, 100.8, 1000)}, ranges, busy=("1H BREAKOUT",))
        b.client.history = lambda *a, **k: pd.DataFrame([{"ts": ts, "open": 100.2, "high": 100.9, "low": 100.1,
                                                          "close": 100.8, "volume": 1}])
        d = Path(tempfile.mkdtemp())
        sent = []
        b.alerts = alerts.Alerts(sent.append, d, "nse", d / "s.json", 8)
        b.alert_seen = set()
        b.check_breakouts(NOW.replace(hour=10, minute=27), ts)
        b.alerts.flush(force=True)
        self.assertEqual(b.trader.opened, [])                            # paper book busy: no trade
        rows = list(csv.DictReader((d / "alerts.csv").open()))
        self.assertEqual((rows[0]["strategy"], rows[0]["side"], rows[0]["symbol"]), ("1H BREAKOUT", "LONG", "A"))
        self.assertEqual(float(rows[0]["stop"]), 98.8)                   # wick stop 96.95 (3.8%) capped at 2%: 98.78 -> 98.8
        self.assertEqual(rows[0]["size"], "5")                           # 2.5L / 50k margin per lot
        self.assertEqual(len(sent), 1)
        b.check_breakouts(NOW.replace(hour=10, minute=42), ts)           # same range again: no second alert
        self.assertEqual(len(list(csv.DictReader((d / "alerts.csv").open()))), 1)


if __name__ == "__main__":
    unittest.main()

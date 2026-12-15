"""15 Dec 2026: NIFTY STRADDLE paper book (straddle.py)."""
import csv
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402
import straddle as S  # noqa: E402
from fyers_client import IST  # noqa: E402


class Pure(unittest.TestCase):
    def test_days_to_expiry_with_holidays(self):
        self.assertEqual(S.days_to_expiry(date(2026, 12, 22), date(2026, 12, 22)), 0)
        self.assertEqual(S.days_to_expiry(date(2026, 12, 21), date(2026, 12, 22)), 1)
        self.assertEqual(S.days_to_expiry(date(2026, 12, 18), date(2026, 12, 22)), 2)          # weekend skipped
        self.assertEqual(S.days_to_expiry(date(2026, 12, 24), date(2026, 12, 29)), 2)          # 25 Dec holiday
        self.assertEqual(S.days_to_expiry(date(2026, 3, 30), date(2026, 4, 1)), 1)            # 31 Mar holiday
        self.assertFalse(S.trading_day(date(2026, 12, 25)))

    def test_rule_b_trigger(self):
        c = [{"open": 100.0, "high": 100.2, "low": 99.9, "close": 100.1}]                       # 09:15, open 100
        c += [{"open": 100.6, "high": 100.62, "low": 100.58, "close": 100.6}] * 12            # +0.6%, tight
        ok, move, rng = S.rule_b_trigger(c, len(c) - 1)
        self.assertTrue(ok)
        self.assertAlmostEqual(move, 0.006)
        c[-3] = {"open": 100.6, "high": 100.9, "low": 100.5, "close": 100.6}                    # range 0.4%: no
        self.assertFalse(S.rule_b_trigger(c, len(c) - 1)[0])
        self.assertFalse(S.rule_b_trigger(c[:5], 4)[0])                                         # < 12 candles

    def test_walk_atm_and_stop(self):
        self.assertAlmostEqual(S.walk([(100, 50), (99.5, 100)], 130), (100 * 50 + 99.5 * 80) / 130)
        self.assertAlmostEqual(S.walk([(100, 10)], 30), 100)                                     # rest at the last level
        self.assertEqual((S.atm(25924.9), S.atm(25925.1)), (25900, 25950))
        self.assertEqual(S.tick_up(120.33 * 1.5), 180.5)

    def test_option_charges(self):
        ch = S.option_charges(120.0, 90.0, 195)                    # 3 lots: sold 120, bought back 90
        # sell 23,400 / buy 17,550 / turnover 40,950
        self.assertEqual(ch, {"brokerage": 40.0, "stt": 35.1, "exch": 14.34, "sebi": 0.04, "stamp": 0.53,
                              "gst": 9.79, "charges": 99.8})


class FakeClient:
    def __init__(self):
        self.px = {"NSE:NIFTYCE": 120.0, "NSE:NIFTYPE": 110.0}
        self.calls = []

    def margin_basket(self, legs):
        return 140000.0

    def depth(self, sym):
        p = self.px[sym]
        return {"bids": [(round(p - 0.1, 2), 500)], "asks": [(round(p + 0.1, 2), 500)], "totalbuyqty": 1, "totalsellqty": 1}

    def ltp(self, syms):
        return {s: self.px[s] for s in syms}

    def history(self, sym, tf, days):
        t0 = datetime(2026, 12, 22, 9, 15, tzinfo=IST)
        return pd.DataFrame([{"ts": pd.Timestamp(t0), "open": 25890.0, "high": 25960.0, "low": 25880.0, "close": 25921.0,
                              "volume": 0}])


class Book(unittest.TestCase):
    def setUp(self):
        self.saved = config.DATA_DIR
        config.DATA_DIR = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: setattr(config, "DATA_DIR", self.saved))
        self.sent = []
        bot = type("B", (), {})()
        bot.client, bot.alerts = FakeClient(), None
        bot.tg = type("T", (), {"send": lambda s, m: self.sent.append(m)})()
        self.s = S.Straddle(bot)
        self.s.load_chain = lambda today: None
        self.s.expiry, self.s.lot, self.s.master_day = date(2026, 12, 22), 65, date(2026, 12, 22)
        self.s.chain = {(25900, "CE"): "NSE:NIFTYCE", (25900, "PE"): "NSE:NIFTYPE"}

    def test_rule_a_day(self):
        now = datetime(2026, 12, 22, 9, 20, 5, tzinfo=IST)
        S.now_ist = lambda: now
        self.s.step(now)
        legs = self.s.st["legs"]
        self.assertEqual([lg["type"] for lg in legs], ["CE", "PE"])
        self.assertEqual((legs[0]["strike"], legs[0]["lots"], legs[0]["qty"]), (25900, 2, 130))   # 3L // 1.4L = 2
        self.assertEqual((legs[0]["entry_fill"], legs[0]["stop"]), (119.9, 179.85))              # +50%
        self.client = self.s.b.client
        self.client.px["NSE:NIFTYCE"] = 180.0                                                     # CE stop
        self.s.last_check = 0
        self.s.monitor()
        self.assertEqual(len(self.s.open_legs()), 1)
        S.now_ist = lambda: now.replace(hour=15, minute=15)
        self.client.px["NSE:NIFTYPE"] = 60.0
        self.s.step(now.replace(hour=15, minute=15, second=1))
        self.assertEqual(self.s.open_legs(), [])
        rows = list(csv.DictReader(open(config.DATA_DIR / "straddle_trades.csv")))
        self.assertEqual([(r["type"], r["exit_reason"]) for r in rows], [("CE", "stop"), ("PE", "15:15")])
        ce = S.option_charges(119.9, 180.1, 130)
        self.assertAlmostEqual(float(rows[0]["net"]), round((119.9 - 180.1) * 130 - ce["charges"], 2), places=2)
        self.assertEqual(self.s.st["trades"], 1)
        self.assertEqual(self.s.st["today"]["status"], "done")
        self.assertTrue(any("stop hit" in m for m in self.sent) and any("closed" in m for m in self.sent))
        d = list(csv.DictReader(open(config.DATA_DIR / "straddle_decisions.csv")))
        self.assertEqual((d[0]["rule"], d[0]["status"], d[0]["strike"], d[0]["lots"]), ("A", "entered", "25900", "2"))

    def test_insufficient_margin_and_drawdown_pause(self):
        now = datetime(2026, 12, 22, 9, 20, 5, tzinfo=IST)
        S.now_ist = lambda: now
        self.s.st["balance"] = 100000.0
        self.s.step(now)
        self.assertEqual(self.s.st["today"]["status"], "skipped")
        self.assertIn("insufficient margin", self.s.st["today"]["reason"])
        self.s.st.update(balance=245000.0)
        self.s.st["today"] = {}
        self.s.step(now)                                                                         # 1 lot
        self.s.b.client.px.update({"NSE:NIFTYCE": 170.0, "NSE:NIFTYPE": 170.0})                  # MTM -7.8k: equity < 240k
        self.s.last_check = 0
        self.s.monitor()
        self.assertTrue(self.s.st["paused"])
        self.assertEqual(self.s.open_legs(), [])
        self.assertIn("resumed", self.s.resume())


if __name__ == "__main__":
    unittest.main()

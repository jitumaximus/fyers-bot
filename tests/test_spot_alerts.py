"""15 Dec 2026: NSE alerts on spot prices, equity charges, paper books on opening entries only."""
import csv
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import alerts  # noqa: E402
import bot  # noqa: E402
import config  # noqa: E402
import spot_alerts  # noqa: E402
import trader  # noqa: E402
from test_candidates import NOW, Base, make, q, rng  # noqa: E402


class Sizing(unittest.TestCase):
    def test_risk_2500_and_value_cap(self):
        self.assertEqual(spot_alerts.spot_size(1000.0, 990.0)[0], 250)              # 2500 / 10
        qty, note = spot_alerts.spot_size(1000.0, 999.0)                            # 2500 shares = 25L > 12.5L
        self.assertEqual(qty, 1250)
        self.assertIn("capped at ₹12.5L", note)
        self.assertNotIn("lot", note)
        self.assertEqual(spot_alerts.spot_size(50000.0, 47000.0)[0], 1)            # 1 share risks 3000

    def test_equity_charges(self):
        c = trader.equity_charges("LONG", 1000.0, 1010.0, 250)                      # buy 2.5L, sell 2.525L
        self.assertEqual(c, {"brokerage": 40.0, "stt": round(252500 * 0.00025, 2), "exch": round(502500 * 0.0000297, 2),
                             "sebi": round(502500 * 10 / 1e7, 2), "stamp": round(250000 * 0.00003, 2),
                             "gst": round(0.18 * (40 + round(502500 * 0.0000297, 2) + round(502500 * 10 / 1e7, 2)), 2),
                             "total_charges": c["total_charges"]})
        self.assertEqual(c["total_charges"], 136.02)   # 40 + STT 63.12 + exch 14.92 + SEBI 0.50 + stamp 7.50 + GST 9.98


class FakeAlertsBot:
    def __init__(self, d, quotes, universe):
        self.alert_seen, self.sent = set(), []
        self.alerts = alerts.Alerts(self.sent.append, d, "nse", Path(d) / "s.json", 8)
        self.universe = universe
        self.client = type("C", (), {"quotes": lambda s, syms: {x: quotes[x] for x in syms if x in quotes},
                                     "history": lambda s, *a, **k: pd.DataFrame()})()

    def tick(self):
        pass


class SpotScan(unittest.TestCase):
    def test_breakout_alert_on_spot_levels(self):
        d = tempfile.mkdtemp()
        uni = {"NSE:ABC26DECFUT": {"spot": "NSE:ABC-EQ", "spot_tick": 0.05, "underlying": "ABC"}}
        b = FakeAlertsBot(d, {"NSE:ABC-EQ": q(99.5, 100.9, 99.4, 100.8)}, uni)
        s = spot_alerts.SpotScan(b)
        s.ranges = {"NSE:ABC-EQ": dict(rng(98, 100), to="2026-11-26 09:15")}
        b15 = NOW.replace(hour=10, minute=15, second=0)
        s.opens = {b15: {"NSE:ABC-EQ": 100.2}}
        s.breakouts(NOW.replace(hour=10, minute=27), b15)
        r = list(csv.DictReader(open(Path(d) / "alerts.csv")))[0]
        self.assertEqual((r["strategy"], r["symbol"], r["side"], float(r["entry"]), float(r["stop"])),
                         ("1H BREAKOUT", "NSE:ABC-EQ", "LONG", 100.8, 98.8))       # wick stop 96.95 capped at 2%
        self.assertEqual(int(r["size"]), 1250)                                      # 2500/2.0 = 1250 shares ≈ 1.26L
        self.assertIn("1,250 shares", r["size_note"])
        self.assertNotIn("lot", r["size_note"])
        s.breakouts(NOW.replace(hour=10, minute=42), b15)                           # same range: no second alert
        self.assertEqual(len(list(csv.DictReader(open(Path(d) / "alerts.csv")))), 1)

    def test_outcome_uses_equity_charges_and_shares(self):
        a = {"symbol": "NSE:ABC-EQ", "size": "1250"}
        self.assertEqual(spot_alerts.qty_for_outcome(a, bot.alert_qty), 1250.0)
        self.assertEqual(spot_alerts.qty_for_outcome({"symbol": "NSE:ABC26DECFUT", "size_note": "2 lot(s) = 500 qty"},
                                                     bot.alert_qty), 500.0)


class OpeningOnly(Base):
    def test_minute12_takes_no_paper_entry(self):
        self.assertTrue(config.BO_OPENING_ONLY)
        ts = pd.Timestamp(NOW.replace(hour=10, minute=15, second=0))
        b = make({"A": q(99.5, 100.9, 99.4, 100.8, 1000)}, {"A": dict(rng(98, 100), to="x")})   # books free
        b.client.history = lambda *a, **k: pd.DataFrame([{"ts": ts, "open": 100.2, "high": 100.9, "low": 100.1,
                                                          "close": 100.8, "volume": 1}])
        b.alerts = None
        b.check_breakouts(NOW.replace(hour=10, minute=27), ts)
        self.assertEqual(b.trader.opened, [])
        b.alerts = alerts.Alerts(lambda m: None, tempfile.mkdtemp(), "nse", Path(tempfile.mkdtemp()) / "s.json", 8)
        b.alert_seen = set()
        b.check_breakouts(NOW.replace(hour=10, minute=42), ts)
        self.assertEqual(b.trader.opened, [])
        r = [x for x in csv.DictReader(trader.CANDIDATES_CSV.open())][-1]
        self.assertEqual((r["taken"], r["reason"]), ("no", "opening entries only (alerts)"))


if __name__ == "__main__":
    unittest.main()

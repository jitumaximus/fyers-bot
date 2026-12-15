"""15 Dec 2026: would-be trades of the alerts (alerts.simulate / Outcomes, bot.alert_qty)."""
import csv
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import alerts  # noqa: E402
import bot  # noqa: E402
import trader  # noqa: E402

T0 = 1797320000 // 60 * 60       # a minute start
END = T0 + 3600
NOFEE = lambda side, e, x, q, sym=None: 0.0  # noqa: E731


def cs(*rows):
    return [{"t": T0 + 60 * (i + 1), "o": o, "h": h, "l": l, "c": c} for i, (o, h, l, c) in enumerate(rows)]


class Simulate(unittest.TestCase):
    def test_target(self):
        r = alerts.simulate("LONG", 100, 99, 102, 10, cs((100, 101, 99.5, 101), (101, 102.5, 100.8, 102.2)), END, NOFEE)
        self.assertEqual((r["status"], r["exit_price"], r["r"]), ("target", 102, 2.0))
        self.assertEqual(r["mfe_r"], 2.5)

    def test_stop_first_when_both_in_one_candle(self):
        r = alerts.simulate("LONG", 100, 99, 102, 10, cs((100, 102.5, 98.5, 101),), END, NOFEE)
        self.assertEqual((r["status"], r["r"]), ("stop", -1.0))

    def test_breakeven_after_1r(self):
        r = alerts.simulate("SHORT", 100, 101, 98, 10, cs((100, 100.2, 98.9, 99.2), (99.2, 100.1, 99.1, 100)), END, NOFEE)
        self.assertEqual((r["status"], r["exit_price"], r["r"]), ("breakeven", 100, 0.0))

    def test_trail_without_target(self):
        rows = cs((100, 101.5, 99.8, 101.4), (101.4, 103.2, 101.3, 103), (103, 104.1, 102.9, 104), (104, 104, 102.9, 103))
        r = alerts.simulate("LONG", 100, 99, None, 10, rows, END, NOFEE)
        # 3.2R -> stop at 2R (102); 4.1R -> stop at 3R (103); the next candle's low 102.9 hits it
        self.assertEqual((r["status"], r["exit_price"], r["r"]), ("trail", 103, 3.0))

    def test_time_exit_and_live_mark(self):
        rows = cs((100, 100.5, 99.6, 100.4), (100.4, 100.6, 100.2, 100.5))
        live = alerts.simulate("LONG", 100, 99, 102, 10, rows, END, NOFEE)
        self.assertEqual((live["status"], live["mark_r"]), ("live", 0.5))
        r = alerts.simulate("LONG", 100, 99, 102, 10, rows + [{"t": END, "o": 100.7, "h": 101, "l": 100.5, "c": 100.9}],
                            END, NOFEE)
        self.assertEqual((r["status"], r["exit_price"], r["r"]), ("time", 100.7, 0.7))

    def test_gap_through_stop_fills_at_open(self):
        r = alerts.simulate("LONG", 100, 99, 102, 10, cs((98.5, 98.8, 98.2, 98.6),), END, NOFEE)
        self.assertEqual((r["exit_price"], r["r"]), (98.5, -1.5))

    def test_r_after_nse_charges(self):
        cost = lambda side, e, x, q: trader.charges(side, e, x, q)["total_charges"]  # noqa: E731
        r = alerts.simulate("LONG", 1000, 990, 1020, 500, cs((1000, 1021, 999, 1020),), END, cost)
        ch = trader.charges("LONG", 1000, 1020, 500)["total_charges"]
        self.assertAlmostEqual(r["r"], round((20 * 500 - ch) / (10 * 500), 3))
        self.assertLess(r["r"], 2.0)


class Store(unittest.TestCase):
    def test_qty_and_csv(self):
        self.assertEqual(bot.alert_qty({"size_note": "2 lot(s) = 3650 qty for ₹2.5L"}), 3650)
        self.assertEqual(bot.alert_qty({"size_note": "1 lot (500) needs ₹300,000, more than ₹2.5L"}), 500)
        d = Path(tempfile.mkdtemp())
        o = alerts.Outcomes(d, NOFEE, lambda a: 10, lambda a: END)
        a = {"id": "x1", "time_ts": T0 + 5, "bot": "nse", "strategy": "1H BREAKOUT", "symbol": "NSE:X", "side": "LONG",
             "entry": 100.0, "stop": 99.0, "target": 102.0}
        self.assertEqual(o.due([a]), [a])
        o.update(a, [{"t": T0, "o": 50, "h": 200, "l": 1, "c": 100}] + cs((100, 100.5, 99.5, 100.3),))   # own minute: ignored
        self.assertEqual(o.rows["x1"]["status"], "live")
        o.mark({"NSE:X": 101.0})
        self.assertEqual(o.rows["x1"]["mark_r"], 1.0)
        o.update(a, cs((100, 100.5, 99.5, 100.3), (100.3, 102.1, 100.2, 102)))
        o.save()
        r = list(csv.DictReader((d / "alert_outcomes.csv").open()))[0]
        self.assertEqual((r["status"], r["exit_reason"], r["r"], r["mark_r"]), ("target", "2R target", "2.0", ""))
        self.assertEqual(o.due([a]), [])
        self.assertEqual(alerts.Outcomes(d, NOFEE, lambda a: 10, lambda a: END).rows["x1"]["status"], "target")


if __name__ == "__main__":
    unittest.main()

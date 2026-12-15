"""Alert confidence score (16 Dec 2026): bands, levels, no look-ahead, symbol weight, percentile, scan flow."""
import csv
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import alerts  # noqa: E402
import confidence as C  # noqa: E402

IST = C.IST
T0 = datetime(2026, 12, 15, 9, 20, tzinfo=IST)


def alert(i, t, sym="NSE:A-EQ", strat="1H BREAKOUT", side="LONG", stop_pct=0.8, d="up", breadth=0):
    return {"id": f"a{i}", "time": t.isoformat(), "strategy": strat, "side": side, "symbol": sym,
            "stop_pct": stop_pct, "mkt_dir": d, "breadth": breadth}


def out(i, exit_t, r, status="stop"):
    return {"id": f"a{i}", "status": status, "exit_time": exit_t.isoformat(), "r": r}


class Bands(unittest.TestCase):
    def test_bands(self):
        ts = lambda h, m: datetime(2026, 12, 15, h, m, tzinfo=IST).timestamp()  # noqa: E731
        self.assertEqual(C.time_band("nse", ts(9, 15)), "09:15-10:30")
        self.assertEqual(C.time_band("nse", ts(10, 30)), "10:30-12:00")
        self.assertEqual(C.time_band("nse", ts(13, 30)), "13:30-15:30")
        self.assertEqual(C.time_band("crypto", ts(5, 30)), "05:30-13:30")
        self.assertEqual(C.time_band("crypto", ts(18, 29)), "13:30-18:30")
        self.assertEqual(C.time_band("crypto", ts(1, 0)), "18:30-02:30")
        self.assertEqual(C.time_band("crypto", ts(2, 30)), "02:30-05:30")
        self.assertEqual([C.stop_band(x) for x in (0.49, 0.5, 1.0, 1.49, 1.5)],
                         ["<0.5%", "0.5-1%", "1-1.5%", "1-1.5%", ">1.5%"])
        self.assertEqual([C.breadth_band(x) for x in (0, 1, 4, 5)], ["0", "1-4", "1-4", "5+"])

    def test_scan_breadth(self):
        rows = [alert(1, T0), alert(2, T0), alert(3, T0, side="SHORT", strat="1H BREAKDOWN"),
                alert(4, T0 + timedelta(minutes=1))]
        self.assertEqual(C.scan_breadth(rows), {"a1": 1, "a2": 1, "a3": 0, "a4": 0})


class Score(unittest.TestCase):
    def history(self, n, r=0.5, sym="NSE:B-EQ", **kw):
        rows = [alert(i, T0 + timedelta(minutes=i), sym=sym, **kw) for i in range(n)]
        return rows, [out(i, T0 + timedelta(minutes=i, seconds=30), r) for i in range(n)]

    def test_warming_up_then_l3(self):
        rows, outs = self.history(29)
        c = C.Confidence("nse", rows)
        new = alert(99, T0 + timedelta(hours=2), sym="NSE:Z-EQ")
        s = c.score(new, outs)
        self.assertEqual((s["conf_level"], s["conf_n"], s["conf"]), ("warm", 29, ""))
        self.assertEqual(C.label(s), "Warming up (n=29)")
        rows, outs = self.history(30, stop_pct=1.2, d="down")         # other bands: only L3 has 30
        s = C.Confidence("nse", rows).score(new, outs)
        self.assertEqual((s["conf_level"], s["conf_n"], s["exp_r"], s["conf"]), ("L3", 30, 0.5, 50))
        self.assertEqual(C.label(s), "Confidence 50 · exp +0.50R · n=30 (L3) · thin data")

    def test_most_specific_level(self):
        rows, outs = self.history(35)                                  # same time / stop / dir / breadth -> L1
        s = C.Confidence("nse", rows).score(alert(99, T0 + timedelta(minutes=50), sym="NSE:Z-EQ"), outs)
        self.assertEqual(s["conf_level"], "L1")
        s = C.Confidence("nse", rows).score(alert(99, T0 + timedelta(minutes=50), sym="NSE:Z-EQ", breadth=3), outs)
        self.assertEqual(s["conf_level"], "L2")                       # breadth band differs
        s = C.Confidence("nse", rows).score(alert(99, T0 + timedelta(hours=3), sym="NSE:Z-EQ"), outs)
        self.assertEqual(s["conf_level"], "L3")                       # 12:20: another time band

    def test_no_look_ahead(self):
        rows, outs = self.history(40)
        late = [dict(o, exit_time=(T0 + timedelta(hours=5)).isoformat()) for o in outs[:20]]   # resolved later
        s = C.Confidence("nse", rows).score(alert(99, T0 + timedelta(hours=1), sym="NSE:Z-EQ"), late + outs[20:])
        self.assertEqual(s["conf_n"], 20)
        self.assertEqual(s["conf_level"], "warm")
        live = [dict(o, status="live") for o in outs]                              # not resolved at all
        self.assertEqual(C.Confidence("nse", rows).score(alert(99, T0 + timedelta(hours=1)), live)["conf_n"], 0)

    def test_symbol_weight(self):
        rows, outs = self.history(30, r=0.0)                          # group avg 0
        srows, souts = [], []
        for i in range(100, 110):                                     # 10 resolved alerts of NSE:Z-EQ at +2R
            srows.append(alert(i, T0 + timedelta(minutes=i - 100), sym="NSE:Z-EQ"))
            souts.append(out(i, T0 + timedelta(minutes=i - 100, seconds=30), 2.0))
        s = C.Confidence("nse", rows + srows).score(alert(99, T0 + timedelta(hours=1), sym="NSE:Z-EQ"), outs + souts)
        n = 40
        w = 10 / 40
        self.assertEqual(s["conf_n"], n)
        self.assertAlmostEqual(s["sym_w"], round(w, 3))
        self.assertAlmostEqual(s["exp_r"], round((1 - w) * (20 / 40) + w * 2.0, 3))

    def test_percentile_of_earlier_scores(self):
        rows, outs = self.history(30)
        c = C.Confidence("nse", rows)
        c.scored = [(T0.timestamp(), x) for x in (0.1, 0.2, 0.5, 0.9)]
        s = c.score(alert(99, T0 + timedelta(hours=1), sym="NSE:Z-EQ"), outs)
        self.assertEqual(s["conf"], round(100 * (2 + 0.5) / 4))       # 0.5: two below, one tie
        s2 = c.score(alert(98, T0 + timedelta(hours=1, minutes=1), sym="NSE:Z-EQ"), outs)
        self.assertEqual(s2["conf"], 60)                                # the first new score now counts too

    def test_backfill_in_time_order(self):
        rows, outs = self.history(31)
        res = C.backfill("nse", list(reversed(rows)), outs, lambda r: "up")
        self.assertEqual([r["id"] for r in res][:2], ["a0", "a1"])
        self.assertEqual((res[-2]["conf_level"], res[-2]["conf_n"]), ("warm", 29))   # a29 sees a0..a28
        self.assertEqual((res[-1]["conf_level"], res[-1]["conf_n"]), ("L1", 30))     # a30 sees a0..a29


class ScanFlow(unittest.TestCase):
    def test_scan_scored_written_and_sent(self):
        d = tempfile.mkdtemp()
        sent = []
        rows, outs = Score().history(40)
        with open(os.path.join(d, "alerts.csv"), "w", newline="") as fh:     # an old-header file is upgraded
            w = csv.DictWriter(fh, fieldnames=alerts.ALERT_COLS[:19], extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        a = alerts.Alerts(sent.append, d, "nse", os.path.join(d, "s.json"), conf="nse", direction=lambda: "up",
                          outcomes=lambda: outs)
        now = datetime.now(IST).replace(microsecond=0)
        for i, sym in enumerate(("NSE:X-EQ", "NSE:Y-EQ")):
            a.add({"id": f"n{i}", "time": now, "bot": "nse", "strategy": "1H BREAKOUT", "symbol": sym, "side": "LONG",
                   "entry": 100.0, "stop": 99.2, "target": 101.6, "stop_pct": 0.8, "size": 1, "size_note": "1 share",
                   "valid_until": now + timedelta(minutes=15), "valid_move_pct": 0.3, "invalid_above": 100.3,
                   "watch_until": now + timedelta(hours=1), "rank": i + 1, "detail": ""})
        self.assertEqual(sent, [])
        got = list(csv.DictReader(open(os.path.join(d, "alerts.csv"))))
        self.assertEqual(len(got), 40)                                    # held until the scan is over
        a.flush(force=True)
        got = list(csv.DictReader(open(os.path.join(d, "alerts.csv"))))[-2:]
        self.assertEqual([(r["breadth"], r["mkt_dir"], r["conf_n"]) for r in got], [("1", "up", "40")] * 2)
        self.assertEqual(len(sent), 1)
        self.assertIn("2 ALERTS", sent[0])
        self.assertIn("n=40 (L", sent[0])

    def test_without_conf_unchanged(self):
        d = tempfile.mkdtemp()
        a = alerts.Alerts(lambda m: None, d, "nse", os.path.join(d, "s.json"))
        now = datetime.now(IST)
        a.add({"id": "x", "time": now, "bot": "nse", "strategy": "1H BREAKOUT", "symbol": "NSE:X-EQ", "side": "LONG",
               "entry": 100.0, "stop": 99.0, "stop_pct": 1.0, "valid_until": now, "watch_until": now})
        self.assertEqual(len(list(csv.DictReader(open(os.path.join(d, "alerts.csv"))))), 1)


if __name__ == "__main__":
    unittest.main()

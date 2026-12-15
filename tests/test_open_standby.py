"""2 Dec 2026: 09:19:30 move band 0.3-2%, ranking (margin skip, liquidity halves, tightest range, tightest stop),
the standby list to 09:45 and the 2% stop cap at the minute-12 check."""
import csv
import sys
import unittest
from datetime import timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot  # noqa: E402
import config  # noqa: E402
import strategy  # noqa: E402
import trader  # noqa: E402
from test_candidates import NOW, Base, make, q, rng  # noqa: E402


def at(hh, mm, ss=0):
    return NOW.replace(hour=hh, minute=mm, second=ss)


def signals():
    with trader.SIGNALS_CSV.open() as f:
        return list(csv.DictReader(f))


class Band(Base):
    def test_031_qualifies_025_and_23_skipped(self):
        ranges = {"K": rng(664.15, 665.9), "L": rng(98, 100), "M": rng(98, 100)}
        quotes = {"K": q(664.9, 667.2, 664.45, 666.95, 1000),   # KALYANKJIL 1 Dec: +0.31% -> qualifies, taken
                  "L": q(100, 100.3, 99.95, 100.25, 1000),      # +0.25% -> outside the band
                  "M": q(100, 102.4, 99.95, 102.3, 1000)}       # +2.3% -> outside the band
        b = make(quotes, ranges)
        b.check_open_breakouts(NOW)
        r = self.rows()
        self.assertEqual((r["K"]["taken"], r["K"]["rank"]), ("yes", "1"))
        self.assertEqual((r["L"]["reason"], r["M"]["reason"]), ("outside move band", "outside move band"))
        self.assertEqual(b.trader.opened, [("1H BREAKOUT", "K")])


class Ranking(unittest.TestCase):
    def c(self, name, turnover, rng_pct, stop_pct):
        return {"sym": name, "turnover": turnover, "range_pct": rng_pct, "stop_pct": stop_pct}

    def test_two_halves(self):
        cs = [self.c("A", 500, 0.009, 0.010),   # most liquid, widest range
              self.c("B", 400, 0.002, 0.010),   # more half, tightest range in it -> 1
              self.c("C", 300, 0.009, 0.005),   # middle of 5 -> more half; same range as A, tighter stop -> 2
              self.c("D", 200, 0.001, 0.003),   # less half, even though its range is the tightest of all -> 4
              self.c("E", 100, 0.004, 0.003)]   # less half -> 5
        ranked = strategy.rank_open(cs)
        self.assertEqual([c["sym"] for c in ranked], ["B", "C", "A", "D", "E"])
        self.assertEqual({c["sym"]: c["liq_half"] for c in ranked},
                         {"A": "more", "B": "more", "C": "more", "D": "less", "E": "less"})
        self.assertEqual([c["rank"] for c in ranked], [1, 2, 3, 4, 5])

    def test_even_count_and_missing_turnover(self):
        ranked = strategy.rank_open([self.c("A", None, 0.001, 0.01), self.c("B", 10, 0.005, 0.01)])
        self.assertEqual([(c["sym"], c["liq_half"]) for c in ranked], [("B", "more"), ("A", "less")])

class RankingRows(Base):
    def test_bot_ranks_by_halves_and_logs(self):
        ranges = {"A": rng(98, 100), "B": {**rng(98, 100), "pct": 0.003}, "C": rng(98, 100), "D": rng(98, 100)}
        quotes = {"A": q(100, 101.6, 99.9, 101.5, 9000),   # most liquid
                  "B": q(100, 101.6, 99.9, 101.5, 100),    # tightest range but least liquid -> less half, rank 3
                  "C": q(100, 101.6, 99.5, 101.5, 5000),   # more half, wider stop than A -> rank 2
                  "D": q(100, 101.6, 99.9, 101.5, 1000)}   # less half, wider range than B -> rank 4
        b = make(quotes, ranges)
        b.check_open_breakouts(NOW)
        self.assertEqual(b.trader.opened, [("1H BREAKOUT", "A")])
        self.assertEqual([(c["sym"], c["rank"], c["liq_half"]) for c in b.standby["1H BREAKOUT"]],
                         [("C", 2, "more"), ("B", 3, "less"), ("D", 4, "less")])   # B: tightest range of the less half
        r = self.rows()
        self.assertEqual([r[x]["liq_half"] for x in "ABCD"], ["more", "less", "more", "less"])
        self.assertEqual([r[x]["standby"] for x in "ABCD"], ["", "listed", "listed", "listed"])


    def test_margin_skip_uses_the_prefetch_scaled_by_price(self):
        ranges = {"A": rng(98, 100), "B": rng(98, 100)}
        b = make({"A": q(100, 101.6, 99.9, 101.5, 100), "B": q(100, 101.6, 99.9, 101.5, 100)}, ranges)
        b.lot_margins = {"A": {"margin": 240_000.0, "price": 97.0, "at": NOW.isoformat()},     # x 101.5/97 = 251,134
                         "B": {"margin": 200_000.0, "price": 100.0, "at": NOW.isoformat()}}    # 203,000
        b.check_open_breakouts(NOW)
        r = self.rows()
        self.assertEqual((r["A"]["taken"], r["A"]["rank"], r["A"]["reason"]), ("no", "", "1 lot needs ₹251,134 > balance"))
        self.assertEqual((r["B"]["taken"], r["B"]["rank"], r["B"]["margin_est"]), ("yes", "1", "203000"))
        self.assertEqual(b.trader.opened, [("1H BREAKOUT", "B")])
        self.assertNotIn("1H BREAKOUT", b.standby)

    def test_entry_message_carries_the_rank(self):
        b = make({"A": q(100, 101.6, 99.9, 101.5, 100)}, {"A": rng(98, 100)})
        seen = []
        b.trader.open = lambda name, sym, *a, **k: seen.append(a[7])      # setup text (goes into the Telegram message)
        b.check_open_breakouts(NOW)
        self.assertIn("rank 1/1 (more liquid half) | 1H range 2.04% | planned stop 1.63%", seen[0])


class Standby(Base):
    """G is taken at 09:19:30 (rank 1), C (rank 2) and A (rank 3) wait on the standby list."""
    def setUp(self):
        super().setUp()
        ranges = {"A": rng(98, 100), "C": rng(98, 100), "G": rng(98, 100)}
        self.quotes = {"A": q(100, 101.2, 99.9, 101.0, 1000),    # +1.0%, less liquid -> rank 3
                       "C": q(100, 101.9, 99.8, 101.8, 3000),    # +1.8%, stop 2.01% -> rank 2
                       "G": q(100, 100.6, 99.9, 100.5, 2000)}    # +0.5%, stop 0.65% -> rank 1, taken
        self.b = make(self.quotes, ranges)
        self.b.check_open_breakouts(NOW)
        self.assertEqual(self.b.trader.opened, [("1H BREAKOUT", "G")])
        self.assertEqual([c["sym"] for c in self.b.standby["1H BREAKOUT"]], ["C", "A"])

    def stopped_out(self):
        self.b.trader.busy.discard("1H BREAKOUT")      # G hit its stop: the book is free again

    def test_book_busy_waits(self):
        self.b.check_standby(at(9, 25))
        self.assertEqual(self.b.trader.opened, [("1H BREAKOUT", "G")])
        self.assertEqual(len(self.b.standby["1H BREAKOUT"]), 2)

    def test_taken_after_a_stop(self):
        self.stopped_out()
        self.quotes["C"] = q(100, 102.0, 99.8, 101.95, 9000)   # low intact, +0.15% vs 101.8, move 1.95%
        self.b.check_standby(at(9, 25))
        self.assertEqual(self.b.trader.opened, [("1H BREAKOUT", "G"), ("1H BREAKOUT", "C")])
        rows = [r for r in csv.DictReader(trader.CANDIDATES_CSV.open()) if r["check"] == "OPEN 5m STANDBY"]
        self.assertEqual([(r["symbol"], r["taken"], r["standby"], r["rank"]) for r in rows], [("C", "yes", "taken", "2")])
        self.assertEqual(float(rows[0]["stop_used"]), 99.75)          # same 5m stop as at 09:19:30
        kinds = [s["type"] for s in signals()]
        self.assertIn("TRIGGER 1H BREAKOUT OPEN 5m STANDBY", kinds)
        self.assertIn("OPEN 5m STANDBY rank 2/3 (more liquid half)", [s for s in signals() if s["symbol"] == "C"][-1]["detail"])
        self.assertEqual([c["sym"] for c in self.b.standby["1H BREAKOUT"]], ["A"])   # A still waits

    def test_dropped_stop_traded_then_moved_06(self):
        self.stopped_out()
        self.quotes["C"] = q(100, 102.0, 99.7, 101.8, 9000)    # 5m low 99.8 traded (day low 99.7)
        self.quotes["A"] = q(100, 101.7, 99.9, 101.61, 1000)   # 101.0 -> 101.61 = +0.6% beyond its 09:19:30 LTP
        self.b.check_standby(at(9, 30))
        self.assertEqual(self.b.trader.opened, [("1H BREAKOUT", "G")])
        rows = {r["symbol"]: r for r in csv.DictReader(trader.CANDIDATES_CSV.open()) if r["check"] == "OPEN 5m STANDBY"}
        self.assertEqual(rows["C"]["standby"], "dropped: stop traded")
        self.assertEqual(rows["A"]["standby"], "dropped: moved more than 0.5%")
        drops = [s for s in signals() if s["type"] == "STANDBY_DROP"]
        self.assertEqual([d["symbol"] for d in drops], ["C", "A"])
        self.assertEqual(self.b.standby, {})

    def test_dropped_on_margin(self):
        self.stopped_out()
        self.quotes["C"] = q(100, 102.0, 99.8, 101.9, 9000)
        self.b.client.margin = lambda fut, qty, side: 300_000.0
        self.b.check_standby(at(9, 30))
        rows = [r for r in csv.DictReader(trader.CANDIDATES_CSV.open()) if r["check"] == "OPEN 5m STANDBY"]
        self.assertEqual([r["standby"] for r in rows], ["dropped: margin", "dropped: margin"])

    def test_back_inside_the_band(self):
        self.stopped_out()
        self.quotes["C"] = q(100, 102.0, 99.8, 100.2, 9000)    # move 0.2% now: below the 0.3% band
        self.quotes["A"] = q(100, 101.7, 99.9, 101.3, 1000)    # +0.3% vs 101.0, move 1.3% -> taken
        self.b.check_standby(at(9, 30))
        self.assertEqual(self.b.trader.opened[-1], ("1H BREAKOUT", "A"))

    def test_no_standby_after_0945(self):
        self.stopped_out()
        self.quotes["C"] = q(100, 102.0, 99.8, 101.9, 9000)
        self.b.check_standby(at(9, 45))
        self.assertEqual(self.b.trader.opened, [("1H BREAKOUT", "G")])
        self.assertEqual(self.b.standby, {})
        self.b.check_standby(at(9, 50))
        self.assertEqual(self.b.trader.opened, [("1H BREAKOUT", "G")])

    def test_config(self):
        self.assertEqual((config.OPEN_BO_STANDBY_UNTIL.strftime("%H:%M"), config.OPEN_BO_STANDBY_MAX_MOVE_PCT),
                         ("09:45", 0.005))


class StandbyRule(unittest.TestCase):
    R = {"low": 99.5, "high": 101.0}

    def test_short_side(self):
        f = strategy.standby_check
        self.assertEqual(f("SHORT", self.R, 100.2, 99.0, 100.0, 98.9, 98.5, 100.2), (True, ""))
        self.assertEqual(f("SHORT", self.R, 100.2, 99.0, 100.0, 98.9, 98.5, 100.25), (False, "stop traded"))
        self.assertEqual(f("SHORT", self.R, 100.2, 99.0, 100.0, 98.4, 98.4, 100.2), (False, "moved more than 0.5%"))
        self.assertEqual(f("SHORT", self.R, 100.2, 99.0, 100.0, 99.6, 98.5, 100.2), (False, "outside move band"))
        self.assertEqual(f("LONG", {"low": 98.0, "high": 100.0}, 99.8, 101.0, 100.0, 0, 99.8, 101), (False, "no price"))


class StopCap(Base):
    def setUp(self):                    # the minute-12 paper entries (15 Dec 2026: off by default, BO_OPENING_ONLY)
        super().setUp()
        saved = config.BO_OPENING_ONLY
        config.BO_OPENING_ONLY = False
        self.addCleanup(lambda: setattr(config, "BO_OPENING_ONLY", saved))

    def test_kalyankjil_minute12_capped_at_2pct(self):
        lv = strategy.levels("LONG", 688.85, 667.05, 1e9, 1, 0.05, False, 0.0, config.BREAKOUT_MAX_STOP_PCT)
        self.assertEqual((lv["stop"], lv["stop_basis"]), (675.1, "2% cap"))   # 688.85 x 0.98 = 675.073, toward entry
        lv = strategy.levels("LONG", 688.85, 667.05, 1e9, 1, 0.05, False, 0.0, None)
        self.assertEqual((lv["stop"], lv["stop_basis"]), (667.0, "candle"))   # without the cap: 3.2%
        lv = strategy.levels("SHORT", 100.0, 103.0, 1e9, 1, 0.05, False, 0.0, 0.02)
        self.assertEqual((lv["stop"], lv["stop_basis"]), (102.0, "2% cap"))
        lv = strategy.levels("LONG", 100.0, 99.0, 1e9, 1, 0.05, False, 0.0, 0.02)
        self.assertEqual((lv["stop"], lv["stop_basis"]), (98.95, "candle"))  # closer than 2%: unchanged
        lv = strategy.levels("LONG", 100.0, 90.0, 50.0, 100, 0.05, False, 0.0, 0.02)
        self.assertEqual((lv["stop"], lv["stop_basis"]), (99.5, "10% capital"))   # the 10% cap is closer still
        self.assertEqual(config.BREAKOUT_MAX_STOP_PCT, 0.02)

    def test_minute12_row_and_message(self):
        k = {"low": 680.0, "high": 685.0, "wick_low": 667.05, "wick_high": 690.0, "pct": 0.0074, "from": "", "to": ""}
        b = make({"K": q(0, 0, 0, 688.85)}, {"K": k})
        ts = pd.Timestamp(NOW.replace(hour=10, minute=15, second=0))
        b.client.history = lambda sym, tf, days: pd.DataFrame(
            [{"ts": ts, "open": 686.0, "high": 689, "low": 685.5, "close": 688.8, "volume": 1}])
        seen = []
        real_open = b.trader.open
        b.trader.open = lambda name, sym, *a, **k: (seen.append((a[5], a[7])), real_open(name, sym))
        b.check_breakouts(NOW.replace(hour=10, minute=27), ts)
        r = self.rows()["K"]
        self.assertEqual((r["taken"], float(r["stop_used"]), r["stop_basis"]), ("yes", 675.1, "2% cap"))
        self.assertAlmostEqual(float(r["stop_pct"]), 1.996, places=3)
        self.assertAlmostEqual(float(r["range_pct"]), 0.74)
        lv, setup = seen[0]
        self.assertEqual(lv["stop_basis"], "2% cap")
        self.assertIn("range stop 667 (3.17%) capped at 2% -> SL 675.1", setup)
        self.assertIn("rank 1 (strongest break first)", setup)

    def test_opening_entries_not_capped(self):
        b = make({"A": q(100, 101.6, 97.0, 101.5, 100)}, {"A": rng(98, 100)})   # 5m low 97: stop 4.4% away
        b.check_open_breakouts(NOW)
        r = self.rows()["A"]
        self.assertEqual((r["taken"], float(r["stop_used"]), r["stop_basis"]), ("yes", 96.95, "candle"))


class HeaderUpgrade(Base):
    def test_old_header_rewritten_once(self):
        old = trader.CAND_COLS[:trader.CAND_COLS.index("qty_filled") + 1]
        with trader.CANDIDATES_CSV.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=old)
            w.writeheader()
            w.writerow({"time": "t0", "symbol": "OLD", "qty_filled": "7"})
        trader._cand_header_ok = None
        trader.log_candidate({"time": "t1", "symbol": "NEW", "standby": "listed"})
        rows = list(csv.DictReader(trader.CANDIDATES_CSV.open()))
        self.assertEqual(list(rows[0].keys()), trader.CAND_COLS)
        self.assertEqual([(r["symbol"], r["qty_filled"], r["standby"]) for r in rows], [("OLD", "7", ""), ("NEW", "", "listed")])
        self.assertFalse(trader.CANDIDATES_CSV.with_name("candidates.csv.tmp").exists())


class MarginPrefetch(Base):
    def test_prefetch_saves_and_estimates(self):
        saved = config.DATA_DIR
        config.DATA_DIR = Path(self.tmp.name)
        try:
            b = make({"A": q(0, 0, 0, 100.0), "B": q(0, 0, 0, 50.0)}, {"A": rng(98, 100), "B": rng(48, 49)})
            self.assertEqual(sorted(b.stale_margins(NOW)), ["A", "B"])
            b.prefetch_margins(NOW, ["A", "B"])
            self.assertEqual(b.lot_margins["A"]["margin"], 50_000.0)     # FakeClient: 50,000 per 100 qty
            self.assertAlmostEqual(b.margin_estimate("A", 110.0), 55_000.0)
            self.assertEqual(b.stale_margins(NOW + timedelta(hours=1)), [])
            self.assertEqual(sorted(b.stale_margins(NOW + timedelta(hours=config.MARGIN_PREFETCH_MAX_AGE_H + 1))),
                             ["A", "B"])
            self.assertEqual(b.load_margins()["B"]["price"], 50.0)        # written to data/lot_margins.json
            self.assertIsNone(b.margin_estimate("C", 10.0))
        finally:
            config.DATA_DIR = saved

    def test_deadline_stops_it(self):
        b = make({"A": q(0, 0, 0, 100.0)}, {"A": rng(98, 100)})
        saved = config.DATA_DIR
        config.DATA_DIR = Path(self.tmp.name)
        try:
            b.prefetch_margins(NOW, ["A"], deadline=NOW)       # bot.now_ist() is 09:19:31 in these tests
        finally:
            config.DATA_DIR = saved
        self.assertEqual(b.lot_margins, {})


if __name__ == "__main__":
    unittest.main()

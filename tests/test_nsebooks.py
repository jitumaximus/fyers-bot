"""Four NSE paper books (16 Dec 2026, nsebooks.py): rules, timing grid, sizing, fills, trades.csv rows, alerts."""
import csv
import os
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402
import nsebooks as N  # noqa: E402
import trader as T  # noqa: E402
from fyers_client import IST  # noqa: E402

D = datetime(2026, 12, 16, tzinfo=IST)          # a Wednesday, trading day


def at(h, m, s=0, day=D):
    return day.replace(hour=h, minute=m, second=s)


class FakeClient:
    def __init__(self):
        self.q, self.depths, self.hist, self.margins, self.calls = {}, {}, {}, {}, []
        self.eq_margin, self.eq_margin_fail = {}, set()

    def quotes(self, syms):
        return {s: self.q[s] for s in syms if s in self.q}

    def ltp(self, syms):
        return {s: float(self.q[s]["lp"]) for s in syms if s in self.q}

    def depth(self, s):
        return self.depths.get(s) or {"bids": [], "asks": [], "totalbuyqty": 0, "totalsellqty": 0}

    def margin(self, s, qty, side):
        self.calls.append(("margin", s, qty))
        return self.margins.get(s, 100000.0) * qty / self.lot_of(s)

    def order_margin(self, s, qty, side):                     # cash MIS: 20% of the value (5x) unless set
        self.calls.append(("order_margin", s, qty))
        if s in self.eq_margin_fail:
            raise RuntimeError("margin error: test")
        return qty * float(self.q[s]["lp"]) * self.eq_margin.get(s, 0.20)

    def lot_of(self, s):
        return 500

    def history(self, s, tf, days):
        rows = self.hist.get((s, tf), [])
        return pd.DataFrame([{"ts": pd.Timestamp(r[0]), "open": r[1], "high": r[2], "low": r[3], "close": r[4],
                              "volume": 0} for r in rows], columns=["ts", "open", "high", "low", "close", "volume"])


class FakeAlerts:
    def __init__(self):
        self.rows = []

    def add(self, a):
        self.rows.append(a)
        return a["id"]


class FakeBot:
    def __init__(self, n=120):
        self.client, self.alerts, self.sent = FakeClient(), FakeAlerts(), []
        self.tg = type("TG", (), {"send": lambda _s, m: self.sent.append(m)})()
        self.trader = type("Tr", (), {"write_live_prices": lambda _s, q: None})()
        self.universe = {f"NSE:S{i}26DECFUT": {"underlying": f"S{i}", "future": f"NSE:S{i}26DECFUT", "lot": 500,
                                               "fut_tick": 0.1, "tick": 0.1, "spot": f"NSE:S{i}-EQ", "spot_tick": 0.05}
                         for i in range(n)}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.old = (config.DATA_DIR, T.TRADES_CSV, T.SIGNALS_CSV)
        config.DATA_DIR, T.TRADES_CSV, T.SIGNALS_CSV = self.dir, self.dir / "trades.csv", self.dir / "signals.csv"
        self.bot = FakeBot()
        self.nb = N.Books(self.bot)

    def tearDown(self):
        config.DATA_DIR, T.TRADES_CSV, T.SIGNALS_CSV = self.old

    def trades(self):
        with open(T.TRADES_CSV) as fh:
            return list(csv.DictReader(fh))


class Pure(unittest.TestCase):
    def test_gap_signals_relative_to_median(self):
        q = {f"F{i}": {"open_price": 100.0, "prev_close_price": 100.0} for i in range(60)}
        q["F1"] = {"open_price": 90.0, "prev_close_price": 100.0}      # -10%
        q["F2"] = {"open_price": 91.5, "prev_close_price": 100.0}      # -8.5%
        q["F3"] = {"open_price": 92.5, "prev_close_price": 100.0}      # -7.5%: not enough
        sig, med, n = N.gap_signals(q)
        self.assertEqual(med, 0.0)
        self.assertEqual([s for s, _, _ in sig], ["F1", "F2"])
        q2 = {k: dict(v, open_price=v["open_price"] - 1) for k, v in q.items()}   # everyone -1%: same relative
        self.assertEqual([s for s, _, _ in N.gap_signals(q2)[0]], ["F1", "F2"])

    def test_snap_signals(self):
        prev = {f"S{i}": 100.0 for i in range(120)}
        now = dict(prev)
        now["S1"], now["S2"], now["S3"] = 96.5, 103.2, 102.9
        sig, med, n = N.snap_signals(now, prev)
        self.assertEqual([(s, round(r, 3)) for s, r, _ in sig], [("S1", -0.035), ("S2", 0.032)])
        self.assertEqual(N.snap_signals(now, {k: v for k, v in prev.items() if k < "S2"})[0], [])   # < 100 stocks

    def test_check_minute_grid(self):
        hits = [t.strftime("%H:%M") for t in (at(9, 15) + timedelta(minutes=i) for i in range(376))
                if N.is_check_minute(t)]
        self.assertEqual(hits[:4], ["09:29", "09:44", "09:59", "10:14"])
        self.assertIn("10:29", hits)
        self.assertIn("14:59", hits)
        self.assertEqual(len(hits), 25)
        self.assertEqual(N.candle15_start(at(10, 29, 3)).strftime("%H:%M"), "10:15")
        self.assertEqual(N.candle15_start(at(14, 59, 3)).strftime("%H:%M"), "14:45")

    def test_next_trading_day(self):
        self.assertEqual(N.next_trading_day(datetime(2026, 12, 18).date()).isoformat(), "2026-12-21")   # Fri -> Mon
        self.assertEqual(N.next_trading_day(datetime(2026, 12, 24).date()).isoformat(), "2026-12-28")   # 25th holiday

    def hourly(self, closes, start=at(9, 15)):
        out, ts = [], start
        for o, h, l, c in closes:
            out.append({"ts": ts, "open": o, "high": h, "low": l, "close": c})
            ts += timedelta(hours=1)
        return out

    def test_flag_stop_caps(self):
        self.assertEqual(N.flag_stop("LONG", 100.0, 99.5, 100.2, 0.05), 99.45)     # low - 1 tick
        self.assertEqual(N.flag_stop("LONG", 100.0, 96.0, 100.2, 0.05), 98.0)      # capped at 2%
        self.assertEqual(N.flag_stop("LONG", 100.0, 99.98, 100.2, 0.05), 99.85)    # at least 0.15%
        self.assertEqual(N.flag_stop("SHORT", 100.0, 99.0, 100.5, 0.05), 100.55)
        self.assertEqual(N.flag_stop("SHORT", 100.0, 99.0, 100.01, 0.05), 100.15)

    def test_walk_fill_and_charges(self):
        self.assertEqual(N.walk_fill([(100.0, 300), (100.1, 300)], 500, 99)[0], 100.04)
        fill, note = N.walk_fill([(100.0, 100)], 300, 99)
        self.assertEqual(fill, 100.0)
        self.assertIn("rest at the last level", note)
        self.assertEqual(N.walk_fill([], 10, 99.5), (99.5, "no depth: LTP"))
        f = N.book_charges(N.GAP, "SHORT", 1000.0, 990.0, 500)
        self.assertEqual(f, T.charges("SHORT", 1000.0, 990.0, 500))
        e = N.book_charges(N.SNAP, "LONG", 1000.0, 1010.0, 250)
        self.assertEqual(e, T.equity_charges("LONG", 1000.0, 1010.0, 250))


class GapBook(Base):
    def test_two_shorts_split_margin_stop_and_1515(self):
        c = self.bot.client
        for i, f in enumerate(self.bot.universe):
            c.q[f] = {"lp": 100.0, "open_price": 100.0, "prev_close_price": 100.0}
        f1, f2, f3 = "NSE:S126DECFUT", "NSE:S226DECFUT", "NSE:S326DECFUT"
        c.q[f1] = {"lp": 88.0, "open_price": 89.0, "prev_close_price": 100.0}   # -11%
        c.q[f2] = {"lp": 91.0, "open_price": 90.5, "prev_close_price": 100.0}   # -9.5%
        c.q[f3] = {"lp": 91.0, "open_price": 91.0, "prev_close_price": 100.0}   # -9%: third, not taken
        for f in (f1, f2, f3):
            c.margins[f] = 20000.0
            c.depths[f] = {"bids": [(c.q[f]["lp"] - 0.1, 100000)], "asks": [(c.q[f]["lp"], 100000)]}
        self.nb.tick(at(9, 19, 59))
        self.assertEqual(self.nb.st["gap"]["status"], "waiting")
        self.nb.tick(at(9, 20, 0))
        g = self.nb.st["gap"]
        self.assertEqual([x["symbol"] for x in g["signals"]], [f1, f2, f3])
        pos = self.nb.book(N.GAP)["positions"]
        self.assertEqual([(p["future"], p["qty"]) for p in pos], [(f1, 3000), (f2, 3000)])   # 125000 / 20000 = 6 lots
        p = pos[0]
        self.assertEqual((p["fut_entry"], p["stop"]), (87.9, 89.7))                         # +2%, tick up
        self.assertFalse(g["signals"][2]["taken"])
        self.assertEqual(len(self.bot.alerts.rows), 3)
        self.assertEqual(self.bot.alerts.rows[2]["strategy"], N.GAP)
        self.assertIn("not taken (max 2 a day)", self.bot.alerts.rows[2]["detail"])
        self.assertEqual(self.bot.alerts.rows[0]["size_note"][:20], "6 lot(s) = 3000 qty ")
        # f1 stop on the LTP, f2 at 15:15
        c.q[f1]["lp"] = 89.8
        c.depths[f1] = {"bids": [(89.7, 10000)], "asks": [(89.8, 10000)]}
        self.nb.last_check = 0
        self.nb.tick(at(10, 0))
        c.depths[f2] = {"bids": [(85.0, 10000)], "asks": [(85.1, 10000)]}
        c.q[f2]["lp"] = 85.0
        self.nb.last_check = 0
        self.nb.tick(at(15, 15, 1))
        rows = self.trades()
        self.assertEqual([(r["strategy"], r["future"], r["reason"]) for r in rows],
                         [(N.GAP, f1, "STOP"), (N.GAP, f2, "15:15 SQUARE-OFF")])
        r = rows[0]
        ch = T.charges("SHORT", 87.9, 89.8, 3000)
        self.assertEqual(float(r["total_charges"]), ch["total_charges"])
        self.assertAlmostEqual(float(r["net_pnl"]), round((87.9 - 89.8) * 3000 - ch["total_charges"], 2))
        self.assertEqual(list(rows[0].keys()), T.TRADE_COLS)
        self.assertEqual(self.nb.book(N.GAP)["positions"], [])
        self.assertTrue(any("[BIG GAP SHORT]" in m and "EXIT" in m for m in self.bot.sent))

    def test_late_start_skips(self):
        self.nb.tick(at(9, 31))
        self.assertEqual(self.nb.st["gap"]["status"], "skipped")


class SnapBook(Base):
    def snap(self, t, moves=None):
        for u in self.bot.universe.values():
            self.bot.client.q[u["spot"]] = {"lp": 100.0}
            self.bot.client.depths[u["spot"]] = {"bids": [(99.95, 10000)], "asks": [(100.0, 10000)]}
        for s, px in (moves or {}).items():
            self.bot.client.q[s] = {"lp": px}
            self.bot.client.depths[s] = {"bids": [(px - 0.05, 10000)], "asks": [(px, 10000)]}
        self.nb.tick(t)

    def test_signal_then_entry_next_close_max_2_and_exits(self):
        for t in (at(9, 25, 2), at(9, 30, 2), at(9, 35, 2)):
            self.snap(t)
        moves = {"NSE:S1-EQ": 96.0, "NSE:S2-EQ": 104.0, "NSE:S3-EQ": 96.5}
        self.snap(at(9, 40, 2), moves)                                # 3 signals at the 09:40 close
        self.assertEqual(self.nb.book(N.SNAP)["positions"], [])        # nothing yet: entry at the next close
        self.assertEqual([a["symbol"] for a in self.bot.alerts.rows], ["NSE:S1-EQ", "NSE:S2-EQ", "NSE:S3-EQ"])
        self.assertEqual(self.bot.alerts.rows[0]["side"], "LONG")
        self.snap(at(9, 45, 2), moves)
        pos = self.nb.book(N.SNAP)["positions"]
        self.assertEqual([(p["spot"], p["side"]) for p in pos], [("NSE:S1-EQ", "LONG"), ("NSE:S2-EQ", "SHORT")])
        self.assertEqual(pos[0]["qty"], int(2.5 * 250000 // 96.0))     # 2.5x the book (16 Dec 2026)
        self.assertEqual(pos[1]["qty"], int(2.5 * 250000 // 104.0))
        self.assertAlmostEqual(pos[0]["margin"], round(pos[0]["qty"] * 96.0 * 0.20, 2))
        self.assertEqual(pos[0]["stop"], 95.0)                         # 96.00 * 0.99 = 95.04 -> tick down 95.00
        self.assertEqual(self.nb.st["snap"]["signals"][2]["reason"], "2 positions open")
        self.assertEqual(pos[0]["exit_by"][11:16], "10:45")
        # S2 (short) stop at +1%; S1 time exit at 10:45
        self.bot.client.q["NSE:S2-EQ"] = {"lp": 105.1}
        self.bot.client.depths["NSE:S2-EQ"] = {"bids": [(105.05, 10000)], "asks": [(105.1, 10000)]}
        self.nb.last_check = 0
        self.nb.tick(at(9, 50, 30))
        self.bot.client.q["NSE:S1-EQ"] = {"lp": 97.0}
        self.bot.client.depths["NSE:S1-EQ"] = {"bids": [(97.0, 10000)], "asks": [(97.05, 10000)]}
        self.nb.last_check = 0
        self.nb.tick(at(10, 45, 5))
        rows = self.trades()
        self.assertEqual([(r["spot"], r["reason"]) for r in rows],
                         [("NSE:S2-EQ", "STOP"), ("NSE:S1-EQ", "TIME EXIT (60 min)")])
        r = rows[1]
        ch = T.equity_charges("LONG", 96.0, 97.0, int(2.5 * 250000 // 96.0))
        self.assertEqual(float(r["total_charges"]), ch["total_charges"])

    def test_missing_snapshot_no_check(self):
        self.snap(at(9, 40, 2), {"NSE:S1-EQ": 90.0})
        self.assertEqual(self.bot.alerts.rows, [])



    def _two_signals(self, moves):
        for t in (at(9, 25, 2), at(9, 30, 2), at(9, 35, 2)):
            self.snap(t)
        self.snap(at(9, 40, 2), moves)
        self.snap(at(9, 45, 2), moves)
        return self.nb.book(N.SNAP)["positions"]

    def test_sized_down_to_free_margin(self):
        # 16 Dec 2026: S1 needs 50% MIS margin -> 2.5x the book needs Rs 3.125L > Rs 2.5L free: sized down to fit;
        # S2 then gets only what is left of the free margin
        self.bot.client.eq_margin["NSE:S1-EQ"] = 0.50
        pos = self._two_signals({"NSE:S1-EQ": 96.0, "NSE:S2-EQ": 104.0})
        self.assertEqual(pos[0]["spot"], "NSE:S1-EQ")
        self.assertLess(pos[0]["qty"], int(2.5 * 250000 // 96.0))
        self.assertLessEqual(pos[0]["margin"], 250000)
        self.assertGreater(pos[0]["qty"] * 96.0, 0.95 * 250000 / 0.50 * 0.99)
        self.assertLessEqual(sum(p["margin"] for p in pos), 250000)
        self.assertLessEqual(sum(p["qty"] * p["fut_entry"] for p in pos), 5 * 250000)

    def test_margin_lookup_failure_uses_20pct(self):
        self.bot.client.eq_margin_fail.add("NSE:S1-EQ")
        pos = self._two_signals({"NSE:S1-EQ": 96.0})
        self.assertEqual(pos[0]["qty"], int(2.5 * 250000 // 96.0))
        self.assertIn("estimate", pos[0]["setup"])

    def test_exposure_never_above_5x(self):
        # a smaller balance: the 2nd position is capped by 5x the balance minus the 1st position's value
        self.nb.book(N.SNAP)["balance"] = 100000.0
        pos = self._two_signals({"NSE:S1-EQ": 96.0, "NSE:S2-EQ": 104.0})
        self.assertEqual(len(pos), 2)
        self.assertLessEqual(sum(p["qty"] * p["fut_entry"] for p in pos), 5 * 100000)
        for p in pos:
            self.assertLessEqual(p["qty"] * p["fut_entry"], 2.5 * 100000 * 1.001)

class FlagBooks(Base):
    def test_setup_entry_trail_and_next_day_exit(self):
        fut = "NSE:S5026DECFUT"
        c = self.bot.client
        # 15m candles: pole 09:15-09:30 (980 -> 1030), then a down-sloping channel with 2 midline touches
        day = [(980, 1012, 979, 1011), (1011, 1031, 1010, 1030), (1029, 1029, 1019, 1022), (1022, 1025, 1017, 1023),
               (1023, 1026, 1020.4, 1024), (1023, 1024, 1011, 1013), (1013, 1020, 1009, 1018),
               (1019, 1022, 1016.5, 1020), (1020, 1023, 1015, 1016)]
        rows = [(at(9, 15) + timedelta(minutes=15 * i), *k) for i, k in enumerate(day)]
        c.hist[(fut, 15)] = rows[:8]                                   # 09:15 .. 11:00 complete at the 11:15 refresh
        self.nb.flag_queue_for = None
        self.bot.universe = {fut: self.bot.universe[fut]}
        self.nb.step(at(11, 15, 21))
        st = [s for s in self.nb.st["setups"] if s["symbol"] == fut]
        self.assertEqual((len(st), st[0]["book"], st[0]["status"], st[0]["pole_end"][11:16]),
                         (1, N.BULL, "watching", "09:30"))
        # 11:44 check: the 11:15 candle completed the flag (ready, 2 touches); the 11:30 candle opened above the
        # midline (~1014.1), dipped to 1014.0 and the LTP 1015.5 is back above it -> BUY
        c.hist[(fut, 1)] = rows + [(at(11, 31), 1016, 1016.5, 1014.0, 1015.6)]
        c.q[fut] = {"lp": 1015.5}
        c.depths[fut] = {"bids": [(1015.4, 5000)], "asks": [(1015.5, 5000)]}
        c.margins[fut] = 120000.0
        with mock.patch.object(N, "now_ist", return_value=at(11, 44, 3)):      # entry_time = the bot's clock
            self.nb.step(at(11, 44, 3))
        s = st[0]
        self.assertEqual((s["chan_status"], s["touches"]), ("ready", 2))
        p = self.nb.book(N.BULL)["positions"][0]
        # stop: the channel's lower line at this candle (1006.09) - 1 tick, rounded down to the tick
        self.assertEqual((p["qty"], p["fut_entry"], p["stop"]), (500, 1015.5, 1005.9))
        self.assertEqual(p["exit_by"][:16], "2026-12-17T15:15")
        self.assertIn("15m channel 7 candles", p["setup"])
        self.assertEqual(self.bot.alerts.rows[-1]["strategy"], N.BULL)
        # 5m close above the channel's upper line (~1021.2 at the 11:45 candle) -> stop to entry
        c.hist[(fut, 5)] = [(at(11, 45), 1016, 1022.5, 1016, 1022.0)]
        self.nb.step(at(11, 50, 9))
        self.assertEqual((p["stop"], p["trail_armed"][11:16]), (1015.5, "11:50"))
        # the 12:15-13:15 hour completes with a low of 1018 -> stop 1018 at the 13:15 refresh
        c.hist[(fut, 15)] = rows + [(at(11, 30), 1016, 1022, 1014, 1021), (at(11, 45), 1021, 1024, 1019, 1023),
                                    (at(12, 0), 1023, 1025, 1020, 1024), (at(12, 15), 1024, 1027, 1018, 1026),
                                    (at(12, 30), 1026, 1028, 1022, 1027), (at(12, 45), 1027, 1029, 1024, 1028),
                                    (at(13, 0), 1028, 1030, 1025, 1029)]
        self.nb.flag_queue_for = None
        self.nb.step(at(13, 15, 21))
        self.assertEqual(p["stop"], 1018)
        self.assertEqual(len([x for x in self.nb.st["setups"] if x["symbol"] == fut]), 1)   # same pole: no new setup
        # not closed at 15:15 today; closed 15:15 next day
        c.q[fut] = {"lp": 1031.0}
        c.depths[fut] = {"bids": [(1031.0, 5000)], "asks": [(1031.1, 5000)]}
        self.nb.last_check = 0
        self.nb.tick(at(15, 15, 5))
        self.assertEqual(len(self.nb.book(N.BULL)["positions"]), 1)
        self.nb.last_check = 0
        self.nb.tick(at(15, 15, 5, day=D + timedelta(days=1)))
        rows_ = self.trades()
        self.assertEqual([(r["strategy"], r["reason"]) for r in rows_], [(N.BULL, "15:15 SQUARE-OFF")])

    def test_dead_flag_is_cancelled(self):
        fut = "NSE:S5026DECFUT"
        c = self.bot.client
        day = [(980, 1012, 979, 1011), (1011, 1031, 1010, 1030), (1029, 1029, 1019, 1022), (1022, 1025, 1017, 1023),
               (1023, 1026, 1020.4, 1024), (1023, 1024, 1011, 1013), (1013, 1020, 1009, 1018)]
        rows = [(at(9, 15) + timedelta(minutes=15 * i), *k) for i, k in enumerate(day)]
        c.hist[(fut, 15)] = rows
        self.nb.flag_queue_for = None
        self.bot.universe = {fut: self.bot.universe[fut]}
        self.nb.step(at(11, 15, 21))
        s = [x for x in self.nb.st["setups"] if x["symbol"] == fut][0]
        # 11:00 candle closes far above the channel -> cancelled at the next check
        c.hist[(fut, 1)] = rows + [(at(11, 0), 1018, 1030, 1017, 1029.9), (at(11, 16), 1029, 1030, 1028, 1029)]
        c.q[fut] = {"lp": 1029}
        self.nb.step(at(11, 29, 3))
        self.assertEqual(s["status"], "cancelled")
        self.assertIn("above the channel", s["reason"])

    def test_old_hourly_setup_is_retired(self):
        s = {"book": N.BULL, "side": "LONG", "symbol": "NSE:S1026DECFUT", "status": "watching", "flag_high": 1,
             "flag_low": 0, "mid": 0.5, "start": at(10, 15).isoformat(), "end": at(16, 15).isoformat()}
        self.nb.st["setups"].append(s)
        self.bot.client.q["NSE:S1026DECFUT"] = {"lp": 1}
        self.nb.step(at(11, 29, 3))
        self.assertEqual((s["status"], s["reason"]), ("cancelled", "replaced by the 15m channel rule"))

    def test_manual_close_request(self):
        fut = "NSE:S5026DECFUT"
        self.nb.book(N.BEAR)["positions"] = [{"spot": fut, "future": fut, "strategy": N.BEAR, "side": "SHORT",
                                              "qty": 500, "lot": 500, "tick": 0.1, "fut_entry": 100.0, "stop": 101.0,
                                              "initial_stop": 101.0, "stop_basis": "1%", "entry_time": at(10, 0).isoformat(),
                                              "exit_by": None, "setup": "x", "margin": 1}]
        self.bot.client.q[fut] = {"lp": 99.5}
        self.bot.client.depths[fut] = {"bids": [(99.4, 5000)], "asks": [(99.5, 5000)]}
        (config.DATA_DIR / "nsebooks_close.json").write_text('{"all": "MANUAL CLOSE (channel deploy)"}')
        self.nb.last_check = 0
        self.nb.tick(at(14, 20, 0))
        self.assertEqual(self.nb.book(N.BEAR)["positions"], [])
        self.assertEqual([(r["strategy"], r["reason"]) for r in self.trades()], [(N.BEAR, "MANUAL CLOSE (channel deploy)")])
        self.assertFalse((config.DATA_DIR / "nsebooks_close.json").exists())

    def test_book_limits(self):
        bk = self.nb.book(N.BEAR)
        bk["positions"] = [{"spot": f"X{i}", "margin": 1} for i in range(3)]
        s = {"book": N.BEAR, "side": "SHORT", "symbol": "NSE:S1026DECFUT", "pole_pct": -2.5, "flag_low": 97.2,
             "flag_high": 98.6, "mid": 97.9, "status": "watching"}
        self.nb.flag_enter(at(11, 14, 3), s, 97.8, {"candle_start": "11:00", "candle_low": 97.7, "candle_high": 97.95})
        self.assertEqual(s["status"], "signal")
        self.assertIn("3 trades open", s["reason"])
        self.assertEqual(len(self.bot.alerts.rows), 1)                # the signal is still an alert


if __name__ == "__main__":
    unittest.main()

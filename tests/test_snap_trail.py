"""SNAP-BACK 3% 15m candle trail (18 Dec 2026, nsebooks.Books.snap_trail15): green candles lift a long's stop to their
low, red candles lower a short's stop to their high; never loosens; the entry candle is skipped; a restart keeps the
stop; a missing candle keeps the stop; "TRAIL STOP" vs "STOP"; the 60-min and 15:15 exits still work."""
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nsebooks as N  # noqa: E402
from test_nsebooks import Base, at  # noqa: E402

S1, S2 = "NSE:S1-EQ", "NSE:S2-EQ"            # S1: LONG @ 96.00 (stop 95.00), S2: SHORT @ 103.95 bid (stop 105.00)


class SnapTrail(Base):
    def setUp(self):
        super().setUp()
        self.clock = at(9, 0)
        self.p = mock.patch.object(N, "now_ist", side_effect=lambda: self.clock)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        super().tearDown()

    def price(self, sym, px):
        self.bot.client.q[sym] = {"lp": px}
        self.bot.client.depths[sym] = {"bids": [(round(px - 0.05, 2), 10000)], "asks": [(px, 10000)]}

    def tick(self, t, books=None):
        self.clock = t
        (books or self.nb).last_check = 0
        (books or self.nb).tick(t)

    def enter(self, first=(9, 25), signal=(9, 40)):
        """three quiet snapshots, then S1 -4% / S2 +4% at the signal close, entry at the next 5m close (+2 s)"""
        for u in self.bot.universe.values():
            self.price(u["spot"], 100.0)
        t = at(*first, 2)
        while t < at(*signal, 2):
            self.tick(t)
            t += timedelta(minutes=5)
        self.price(S1, 96.0)
        self.price(S2, 104.0)
        self.tick(at(*signal, 2))
        self.tick(at(*signal, 2) + timedelta(minutes=5))
        pos = {p["spot"]: p for p in self.nb.book(N.SNAP)["positions"]}
        self.assertEqual(sorted(pos), [S1, S2])
        return pos

    def candles(self, sym, *rows):
        """rows: (HH:MM, open, high, low, close) on the test day"""
        self.bot.client.hist[(sym, 15)] = [(at(int(h[:2]), int(h[3:])), o, hi, lo, c) for h, o, hi, lo, c in rows]

    def moves(self):
        return [m for m in self.bot.sent if m.startswith("📈")]

    def test_long_green_only_short_red_only_never_loosens_entry_candle_skipped(self):
        pos = self.enter()
        s1, s2 = pos[S1], pos[S2]
        self.assertEqual((s1["stop"], s2["stop"]), (95.0, 105.0))
        self.assertEqual((s1["trail_rule"], s1["entry_time"][11:19]), ("15m", "09:45:02"))
        # 09:45 = the entry candle (started before the 09:45:02 entry): ignored even though it would move both stops
        self.candles(S1, ("09:45", 95.9, 96.5, 95.8, 96.4))
        self.candles(S2, ("09:45", 104.1, 104.2, 103.0, 103.5))
        self.tick(at(10, 0, 2))                                       # before the 3 s delay: nothing read
        self.assertEqual(self.nb.trail_try, {})
        self.tick(at(10, 0, 4))
        self.assertEqual((s1["stop"], s2["stop"]), (95.0, 105.0))
        # 10:00: red for the long (no move), green for the short (no move)
        self.candles(S1, ("09:45", 95.9, 96.5, 95.8, 96.4), ("10:00", 96.5, 96.6, 96.0, 96.2))
        self.candles(S2, ("09:45", 104.1, 104.2, 103.0, 103.5), ("10:00", 103.0, 103.5, 102.9, 103.4))
        self.tick(at(10, 15, 4))
        self.assertEqual((s1["stop"], s2["stop"]), (95.0, 105.0))
        self.assertEqual(self.moves(), [])
        # 10:15: green for the long -> its low; red for the short -> its high
        self.candles(S1, ("10:00", 96.5, 96.6, 96.0, 96.2), ("10:15", 96.2, 96.9, 95.6, 96.8))
        self.candles(S2, ("10:00", 103.0, 103.5, 102.9, 103.4), ("10:15", 103.4, 104.4, 103.1, 103.2))
        self.tick(at(10, 30, 4))
        self.assertEqual((s1["stop"], s2["stop"]), (95.6, 104.4))
        self.assertEqual(self.moves(), ["📈 S1 [SNAP-BACK 3%] stop 95.0 -> 95.6 (15m 10:15 green candle low)",
                                        "📈 S2 [SNAP-BACK 3%] stop 105.0 -> 104.4 (15m 10:15 red candle high)"])
        # 10:30: green with a LOWER low (long) / red with a HIGHER high (short): the stops never loosen
        self.candles(S1, ("10:15", 96.2, 96.9, 95.6, 96.8), ("10:30", 96.8, 97.0, 95.3, 96.9))
        self.candles(S2, ("10:15", 103.4, 104.4, 103.1, 103.2), ("10:30", 103.6, 104.9, 103.0, 103.1))
        self.nb.snap_trail15(at(10, 44, 0))                            # (10:30 hasn't closed yet: nothing)
        self.clock = at(10, 45, 4)
        self.nb.snap_trail15(at(10, 45, 4))                            # trail only (the exits are tested below)
        self.assertEqual((s1["stop"], s2["stop"]), (95.6, 104.4))
        self.assertEqual(len(self.moves()), 2)

    def test_trail_stop_reason_and_60_min_exit(self):
        pos = self.enter()
        self.candles(S1, ("10:00", 96.0, 96.9, 95.7, 96.8))           # green: long stop 95.0 -> 95.7
        self.tick(at(10, 15, 4))
        self.assertEqual(pos[S1]["stop"], 95.7)
        self.price(S1, 95.65)                                         # LTP through the trailed stop
        self.tick(at(10, 20, 30))
        self.price(S2, 103.0)
        self.tick(at(10, 45, 5))                                      # S2 untouched: the 60-min exit
        self.assertEqual([(r["spot"], r["reason"]) for r in self.trades()],
                         [(S1, "TRAIL STOP"), (S2, "TIME EXIT (60 min)")])
        self.assertEqual(self.nb.book(N.SNAP)["positions"], [])

    def test_first_stop_keeps_reason_stop(self):
        self.enter()
        self.price(S2, 105.1)                                         # the 1% stop, never trailed
        self.tick(at(9, 50, 30))
        self.assertEqual([(r["spot"], r["reason"]) for r in self.trades()], [(S2, "STOP")])

    def test_restart_keeps_the_stop(self):
        pos = self.enter()
        self.candles(S1, ("10:00", 96.0, 96.9, 95.7, 96.8))
        self.tick(at(10, 15, 4))
        self.assertEqual(pos[S1]["stop"], 95.7)
        nb2 = N.Books(self.bot)                                       # a restart: state from nsebooks_state.json
        p2 = {p["spot"]: p for p in nb2.book(N.SNAP)["positions"]}[S1]
        self.assertEqual((p2["stop"], p2["initial_stop"], p2["trail_last"][11:16]), (95.7, 95.0, "10:00"))
        # the 10:00 candle again (already used) + 10:15 green, higher low: only 10:15 counts, one more message
        self.candles(S1, ("10:00", 96.0, 96.9, 95.7, 96.8), ("10:15", 96.8, 97.2, 96.1, 97.0))
        self.tick(at(10, 30, 4), books=nb2)
        self.assertEqual(p2["stop"], 96.1)
        self.assertEqual(len(self.moves()), 2)
        self.assertEqual(self.moves()[-1], "📈 S1 [SNAP-BACK 3%] stop 95.7 -> 96.1 (15m 10:15 green candle low)")

    def test_missing_candle_keeps_the_stop_and_logs(self):
        pos = self.enter()
        self.candles(S1, ("09:45", 96.0, 96.5, 95.9, 96.4))           # history without the 10:00 candle
        self.tick(at(10, 15, 4))
        self.assertIsNone(pos[S1]["trail_last"])                      # waiting for it
        with mock.patch.object(N.time, "time", return_value=1e12):    # past the retry spacing
            with self.assertLogs("nsebooks", "WARNING") as lg:
                self.tick(at(10, 16, 5))                              # > 60 s after the close: give up
        self.assertTrue(any("10:00 15m candle is not available: stop 95.0 kept" in m for m in lg.output))
        self.assertEqual((pos[S1]["stop"], pos[S1]["trail_last"][11:16]), (95.0, "10:00"))
        self.candles(S1, ("10:00", 96.0, 96.9, 95.7, 96.8))           # turns up late: not used
        self.tick(at(10, 20, 4))
        self.assertEqual(pos[S1]["stop"], 95.0)

    def test_1515_square_off_still_works(self):
        pos = self.enter(first=(13, 55), signal=(14, 10))             # the last signal: entry 14:15:02, exit 15:15
        self.assertEqual(pos[S1]["exit_by"][11:16], "15:15")
        self.candles(S1, ("14:30", 96.0, 96.9, 95.7, 96.8), ("14:45", 96.8, 97.3, 96.4, 97.2))
        self.tick(at(14, 45, 4))
        self.tick(at(15, 0, 4))
        self.assertEqual(pos[S1]["stop"], 96.4)
        self.price(S1, 97.0)
        self.tick(at(15, 15, 5))
        self.assertEqual(sorted((r["spot"], r["reason"]) for r in self.trades()),
                         [(S1, "15:15 SQUARE-OFF"), (S2, "15:15 SQUARE-OFF")])


if __name__ == "__main__":
    unittest.main()

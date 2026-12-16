import unittest

import flagchannel as FC


def c(o, h, l, cl):
    return {"open": o, "high": h, "low": l, "close": cl}


def bull_day():
    """Pole 980 -> 1030 in 2 candles, then a down-sloping channel (upper ~1028 -> ~1022, lower ~1014 -> ~1008),
    midline ~1021 -> ~1015, touched from above twice (candles 3 and 6)."""
    return [
        c(980, 1012, 979, 1011),      # pole 1
        c(1011, 1031, 1010, 1030),    # pole 2 (top 1031)
        c(1029, 1029, 1019, 1022),    # flag 1
        c(1022, 1025, 1017, 1023),    # flag 2
        c(1023, 1026, 1020.4, 1024),  # flag 3: touch from above (low ~ midline)
        c(1023, 1024, 1011, 1013),    # flag 4: down to the lower line
        c(1013, 1020, 1009, 1018),    # flag 5
        c(1019, 1022, 1016.5, 1020),  # flag 6: touch from above
        c(1020, 1023, 1015, 1016),    # flag 7
    ]


class Fit(unittest.TestCase):
    def test_parallel_lines_bound_the_candles(self):
        cs = bull_day()[2:]
        ch = FC.fit(cs)
        for x, k in enumerate(cs):
            lo, mid, hi = FC.lines(ch, x)
            self.assertLessEqual(k["high"], hi + 1e-9)
            self.assertGreaterEqual(k["low"], lo - 1e-9)
            self.assertAlmostEqual(mid, (lo + hi) / 2)
        self.assertLess(ch["b"], 0)


class Find(unittest.TestCase):
    def test_forming_until_four_flag_candles(self):
        s = FC.find(bull_day()[:5])
        self.assertEqual(s["side"], "LONG")
        self.assertEqual(s["status"], "forming")
        self.assertEqual(s["pole_end"], 1)

    def test_ready_with_two_touches(self):
        s = FC.find(bull_day())
        self.assertEqual(s["status"], "ready", s)
        self.assertGreaterEqual(s["touches"], 2)
        self.assertLess(s["next"]["mid"], s["next"]["upper"])

    def test_close_above_the_channel_kills_it(self):
        cs = bull_day()[:7] + [c(1018, 1030, 1017, 1029.5)]
        s = FC.find(cs)
        self.assertEqual(s["status"], "dead")
        self.assertIn("above the channel", s["reason"])

    def test_more_than_half_the_pole_kills_it(self):
        cs = bull_day()[:4] + [c(1023, 1023, 1010, 1012), c(1012, 1013, 1000, 1004)]
        s = FC.find(cs)
        self.assertEqual(s["status"], "dead")

    def test_rising_channel_is_not_a_bull_flag(self):
        cs = bull_day()[:2] + [c(1028, 1029, 1018, 1020), c(1020, 1023, 1019, 1022), c(1022, 1025, 1021, 1024),
                               c(1024, 1027, 1023, 1026), c(1026, 1029, 1025, 1028)]
        s = FC.find(cs)
        self.assertNotEqual(s and s["status"], "ready")

    def test_no_pole_no_flag(self):
        cs = [c(1000, 1003, 998, 1001)] * 8
        self.assertIsNone(FC.find(cs))

    def test_bear_mirror(self):
        cs = [c(2000 - (k["open"] - 1000), 2000 - (k["low"] - 1000), 2000 - (k["high"] - 1000),
                2000 - (k["close"] - 1000)) for k in bull_day()]
        s = FC.find(cs)
        self.assertEqual(s["side"], "SHORT")
        self.assertEqual(s["status"], "ready", s)


class Entry(unittest.TestCase):
    def test_touch_and_bounce_enters(self):
        s = FC.find(bull_day())
        m, t = s["next"]["mid"], s["tol"]
        self.assertTrue(FC.entry(s, m + 2, m - 0.5, m + 3, m + 1))

    def test_no_touch_no_entry(self):
        s = FC.find(bull_day())
        m, t = s["next"]["mid"], s["tol"]
        self.assertFalse(FC.entry(s, m + 2, m + t + 1, m + 3, m + 2.5))

    def test_back_below_the_midline_no_entry(self):
        s = FC.find(bull_day())
        m = s["next"]["mid"]
        self.assertFalse(FC.entry(s, m + 2, m - 1, m + 2, m - 0.5))

    def test_forming_flag_no_entry(self):
        self.assertFalse(FC.entry(FC.find(bull_day()[:5]), 1020, 1019, 1021, 1020.5))


if __name__ == "__main__":
    unittest.main()

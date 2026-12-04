"""4 Dec 2026: stock futures only - index futures (EXCLUDE_INDEX_FUTURES names and every index-type future in the
symbol master) are left out of the universe, so of every book, the 09:19:30 check and the standby list."""
import os
import sys
import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402
import fyers_client as F  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
EXP = int(datetime(2026, 12, 29, 15, 30, tzinfo=IST).timestamp())


def master(rows):
    """Rows of (type, symbol, underlying) -> a symbol-master-like frame (columns 0..16 as Fyers' NSE_FO.csv)."""
    out = []
    for typ, sym, und in rows:
        r = [""] * 17
        r[2], r[3], r[4], r[8], r[9], r[13], r[16] = typ, 75, 0.05, EXP, sym, und, "XX"
        out.append(r)
    return pd.DataFrame(out)


ROWS = [("11", "NSE:NIFTY26DECFUT", "NIFTY"), ("11", "NSE:BANKNIFTY26DECFUT", "BANKNIFTY"),
        ("11", "NSE:FINNIFTY26DECFUT", "FINNIFTY"), ("11", "NSE:MIDCPNIFTY26DECFUT", "MIDCPNIFTY"),
        ("11", "NSE:NIFTYNXT5026DECFUT", "NIFTYNXT50"), ("11", "NSE:NIFTYFPI26DECFUT", "NIFTYFPI"),
        ("13", "NSE:RELIANCE26DECFUT", "RELIANCE"), ("13", "NSE:SBIN26DECFUT", "SBIN")]


class IndexFutures(unittest.TestCase):
    def test_only_stock_futures_in_the_universe(self):
        uni = F.build_universe(master(ROWS), pd.DataFrame(), date(2026, 12, 4))
        self.assertEqual(sorted(uni), ["NSE:RELIANCE26DECFUT", "NSE:SBIN26DECFUT"])
        self.assertEqual(F.EXCLUDED, ["BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTY", "NIFTYFPI", "NIFTYNXT50"])

    def test_named_underlying_excluded_even_if_typed_as_stock(self):
        uni = F.build_universe(master([("13", "NSE:SENSEX26DECFUT", "SENSEX"), ("13", "NSE:SBIN26DECFUT", "SBIN")]),
                               pd.DataFrame(), date(2026, 12, 4))
        self.assertEqual(list(uni), ["NSE:SBIN26DECFUT"])
        self.assertEqual(F.EXCLUDED, ["SENSEX"])

    def test_config_list(self):
        for x in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX"):
            self.assertIn(x, config.EXCLUDE_INDEX_FUTURES)
        self.assertFalse(config.INCLUDE_INDICES)

    def test_universe_list_cannot_bring_an_index_back(self):
        old = config.UNIVERSE
        config.UNIVERSE = "NIFTY,SBIN"
        try:
            uni = F.build_universe(master(ROWS), pd.DataFrame(), date(2026, 12, 4))
        finally:
            config.UNIVERSE = old
        self.assertEqual(list(uni), ["NSE:SBIN26DECFUT"])


if __name__ == "__main__":
    unittest.main()

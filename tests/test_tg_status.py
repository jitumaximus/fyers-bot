"""16 Dec 2026: login/start text counts the live books + new books; Telegram errors never log the bot token."""
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import bot  # noqa: E402
import config  # noqa: E402
import telegram_bot  # noqa: E402


class BooksLine(unittest.TestCase):
    def test_counts_live_and_new_books(self):
        fake = types.SimpleNamespace(trader=types.SimpleNamespace(retired=lambda b: "RSI" in b),
                                     nb=object(), straddle=object())
        text = bot.Bot.books_line(fake)
        self.assertIn("2 futures books", text)
        self.assertIn("4 new NSE books", text)
        self.assertIn("NIFTY STRADDLE", text)

    def test_without_new_books(self):
        fake = types.SimpleNamespace(trader=types.SimpleNamespace(retired=lambda b: False), nb=None, straddle=None)
        self.assertEqual(bot.Bot.books_line(fake), f"{len(bot.BOOKS)} futures books × ₹{config.STARTING_CAPITAL:,.0f}")


class Redact(unittest.TestCase):
    def test_token_removed(self):
        with mock.patch.object(config, "TELEGRAM_TOKEN", "123456:ABC-def_XYZ"):
            out = telegram_bot._redact(Exception("url: /bot123456:ABC-def_XYZ/getUpdates?timeout=30"))
        self.assertNotIn("ABC-def_XYZ", out)
        self.assertIn("/bot<token>/getUpdates", out)

    def test_other_token_pattern_removed(self):
        out = telegram_bot._redact(Exception("url: /bot999:Other_tok-1/sendMessage"))
        self.assertNotIn("Other_tok", out)


if __name__ == "__main__":
    unittest.main()

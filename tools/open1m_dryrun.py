#!/usr/bin/env python3
"""Dry run of the 09:15:50 OPEN 1M check on a past day (15 Dec 2026). No orders, no state written.

    venv/bin/python tools/open1m_dryrun.py 2026-12-14 [2026-12-11]

Ranges = the 1H ranges the live bot logged at the previous trading day's last refresh (signals.csv RANGE_1H rows of
the latest minute that day). The quote at 09:15:50 is rebuilt from each range symbol's first 1-minute candle of the
day (open / high / low = that candle's, LTP = its close, volume = its volume): one 1m history call per symbol (the live
check needs none, it uses batched quotes). Then bot.check_open_breakouts(tf="1m") runs unchanged with a paper trader
that only records, a flat order book at the LTP and the bot's prefetched 1-lot margins (lot_margins.json), so the
output shows which symbols would have triggered, their rank, levels and the scan time (compute only; the live scan adds
~1 quote call per 50 symbols at 2.5 calls/s plus the entry's depth / margin calls)."""
import csv
import json
import re
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402

LIVE = Path.home() / "fyers_bot" / "data"
config.DATA_DIR = Path(tempfile.mkdtemp())            # nothing of the live bot is written
import bot  # noqa: E402
import fyers_client  # noqa: E402
import trader  # noqa: E402
from fyers_client import IST, FyersClient  # noqa: E402

fyers_client.TOKEN_FILE = LIVE / "token.json"        # the bot's login (read only; the SDK logs go to the temp dir)
trader.CANDIDATES_CSV = config.DATA_DIR / "candidates.csv"
trader.SIGNALS_CSV = config.DATA_DIR / "signals.csv"


def ranges_from_signals(prev_day):
    rows = [r for r in csv.reader((LIVE / "signals.csv").open()) if len(r) >= 4 and r[2] == "RANGE_1H"
            and r[0].startswith(prev_day)]
    last = max(r[0][:16] for r in rows)
    out = {}
    for r in rows:
        if r[0][:16] == last:
            m = re.match(r"([\d.]+)-([\d.]+) \(([\d.]+)%\)", r[3])
            lo, hi, pct = float(m.group(1)), float(m.group(2)), float(m.group(3)) / 100
            out[r[1]] = {"low": lo, "high": hi, "pct": pct, "wick_low": lo, "wick_high": hi, "from": "", "to": last}
    return out, last


class Paper:
    paper = True

    def __init__(self, balances):
        self.bal, self.opened = balances, []

    def can_enter(self, b):
        return b not in [x[0] for x in self.opened]

    def balance(self, b):
        return self.bal[b]

    def retired(self, b):
        return b in config.RETIRED_BOOKS

    def in_cooldown(self, *a):
        return False

    def positions(self):
        return []

    def open(self, name, spot, future, side, qty, spot_entry, fut_ref, lv, margin, setup, fut_tick, fill=None, lot=None):
        self.opened.append((name, spot, side, qty, fut_ref, lv, margin))


class Replay:
    def __init__(self, quotes, margins, universe):
        self.q, self.m, self.u, self.calls = quotes, margins, universe, []

    def quotes(self, syms):
        self.calls.append("quotes")
        return {s: self.q[s] for s in syms if s in self.q}

    def ltp(self, syms):
        return {s: float(self.q[s]["lp"]) for s in syms if s in self.q}

    def depth(self, sym):
        px = float(self.q[sym]["lp"])
        return {"bids": [(px, 1e9)], "asks": [(px, 1e9)], "totalbuyqty": 1.0, "totalsellqty": 1.0}

    def margin(self, fut, qty, side):
        e = self.m.get(fut)
        if not e:
            raise RuntimeError("no prefetched margin")
        return e["margin"] * float(self.q[fut]["lp"]) / e["price"] * qty / self.u[fut]["lot"]


def main():
    day = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else date.today() - timedelta(days=1)
    prev = sys.argv[2] if len(sys.argv) > 2 else (day - timedelta(days=3 if day.weekday() == 0 else 1)).isoformat()
    ranges, at = ranges_from_signals(prev)
    print(f"{len(ranges)} 1H ranges from the live bot's {at} refresh")
    client = FyersClient()
    if not client.token_valid():
        raise SystemExit("Fyers token not valid")
    master = json.loads((LIVE / "lot_margins.json").read_text())
    import requests                    # streamed line by line (the whole master in pandas needs > 150 MB)
    lot, tick = {}, {}
    with requests.get(fyers_client.SYMBOL_MASTER_URL, timeout=60, stream=True) as resp:
        for line in resp.iter_lines(decode_unicode=True):
            f = (line or "").split(",")
            if len(f) > 9 and f[9] in ranges:
                lot[f[9]], tick[f[9]] = int(float(f[3])), float(f[4])
    first = datetime.combine(day, datetime.min.time(), IST).replace(hour=9, minute=15)
    quotes, t0 = {}, time.time()
    tt = str(int(datetime.combine(day, datetime.min.time(), IST).timestamp()) + 19800 - 19800)
    for sym in ranges:
        df = client.history(sym, 1, days=(date.today() - day).days + 1)
        row = df[df["ts"] == first] if not df.empty else df
        if row.empty:
            continue
        c = row.iloc[0]
        quotes[sym] = {"lp": float(c["close"]), "open_price": float(c["open"]), "high_price": float(c["high"]),
                       "low_price": float(c["low"]), "volume": float(c["volume"]), "tt": tt}
    print(f"first 1m candles: {len(quotes)} of {len(ranges)} ({time.time() - t0:.0f} s of history calls)")
    st = json.loads((LIVE / "state.json").read_text())
    universe = {s: {"future": s, "lot": lot.get(s, 1), "tick": tick.get(s, 0.05), "fut_tick": tick.get(s, 0.05),
                    "underlying": s} for s in ranges}
    b = bot.Bot.__new__(bot.Bot)
    b.client, b.ranges, b.universe = Replay(quotes, master, universe), ranges, universe
    b.trader = Paper({k: v["balance"] for k, v in st["books"].items()})
    b.tg = type("T", (), {"send": lambda *a: None, "messages": lambda *a: []})()
    b.last_poll, b.last_seen, b.arms, b.lot_margins, b.standby = 0.0, {}, {}, master, {}
    now = first.replace(second=50)
    bot.now_ist = lambda: now.replace(second=52)
    t1 = time.perf_counter()
    b.check_open_breakouts(now, tf="1m")
    dt = time.perf_counter() - t1
    print(f"\nscan + ranking + entries (compute, replayed quotes): {dt * 1000:.0f} ms; live adds "
          f"{(len(ranges) + 49) // 50} quote call(s) (~{(len(ranges) + 49) // 50 / config.API_CALLS_PER_SEC:.1f} s) "
          f"+ per entry ~5 calls (depth, 2 margin, LTP, IOC child) ~2 s")
    rows = list(csv.DictReader(trader.CANDIDATES_CSV.open())) if trader.CANDIDATES_CSV.exists() else []
    print(f"\n{'book':13} {'symbol':22} {'side':5} {'rank':>4} {'move%':>6} {'range%':>6} {'LTP':>9} {'1m O/H/L':>26} "
          f"{'stop%':>6}  result")
    for r in sorted(rows, key=lambda r: (r["book"], r["rank"] or "99")):
        qv = quotes.get(r["symbol"], {})
        ohl = f"{qv.get('open_price', 0):g}/{qv.get('high_price', 0):g}/{qv.get('low_price', 0):g}"
        res = "ENTER" if r["taken"] == "yes" else (r["reason"] or "") + (f" [{r['standby']}]" if r.get("standby") else "")
        print(f"{r['book']:13} {r['symbol'].replace('NSE:', ''):22} {r['side']:5} {r['rank'] or '-':>4} "
              f"{float(r['move_pct'] or 0):>6.2f} {float(r['range_pct'] or 0):>6.2f} {float(r['ltp'] or 0):>9g} "
              f"{ohl:>26} {r['stop_pct'] and float(r['stop_pct']) or 0:>6.2f}  {res}")
    for name, spot, side, qty, px, lv, margin in b.trader.opened:
        print(f"\nWOULD ENTER {name}: {side} {spot.replace('NSE:', '')} qty {qty} @ {px:g} | stop {lv['stop']} "
              f"({abs(px - lv['stop']) / px * 100:.2f}%, {lv['stop_basis']}) | BE at {lv['breakeven_at']} | no target "
              f"(trail from 3R) | margin ≈ ₹{margin:,.0f}")
    if not b.trader.opened:
        print("\nno entry")
    # what happened next: the day's 5m candles of each would-be entry (stop hit? best R?)
    for name, spot, side, qty, px, lv, margin in b.trader.opened:
        df = client.history(spot, 5, days=(date.today() - day).days + 1)
        df = df[df["ts"].dt.date == day]
        r = abs(px - lv["stop"])
        sgn = 1 if side == "LONG" else -1
        hit = None
        best = 0.0
        for _, c in df.iterrows():
            adverse = c["low"] if side == "LONG" else c["high"]
            fav = c["high"] if side == "LONG" else c["low"]
            if (adverse - lv["stop"]) * sgn <= 0:
                hit = c["ts"].strftime("%H:%M")
                break
            best = max(best, (fav - px) * sgn / r)
        print(f"after entry ({spot.replace('NSE:', '')}, 5m candles): " +
              (f"stop {lv['stop']} touched in the {hit} candle; best before that {best:.1f}R" if hit else
               f"stop not touched all day; best {best:.1f}R"))


if __name__ == "__main__":
    main()

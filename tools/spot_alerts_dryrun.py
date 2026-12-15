#!/usr/bin/env python3
"""Dry run of the NSE spot alerts (15 Dec 2026) on today's data: no Telegram, nothing of the live bot written.
    venv/bin/python tools/spot_alerts_dryrun.py
Builds the spot universe (F&O stocks' -EQ listings, streamed symbol masters), runs SpotScan.refresh (1H ranges + 2H RSI
arms), the 5m / 15m divergence checks and the minute-12 breakout check now (the 15m open taken from the 15m candle
here; live it is a quote snapshot at the candle's start), and prints the alerts it would send."""
import csv
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402

LIVE = Path.home() / "fyers_bot" / "data"
config.DATA_DIR = Path(tempfile.mkdtemp())
import alerts  # noqa: E402
import fyers_client  # noqa: E402
import requests  # noqa: E402
import spot_alerts  # noqa: E402
from fyers_client import FyersClient, now_ist  # noqa: E402

fyers_client.TOKEN_FILE = LIVE / "token.json"


def universe():
    fut, eq = {}, {}
    y, m = fyers_client.target_month(date.today())
    with requests.get(fyers_client.SYMBOL_MASTER_URL, timeout=60, stream=True) as r:
        for line in r.iter_lines(decode_unicode=True):
            f = (line or "").split(",")
            if len(f) > 16 and f[9].endswith("FUT") and f[2] == config.STOCK_FUTURE_TYPE and f[13] not in \
                    config.EXCLUDE_INDEX_FUTURES:
                fut.setdefault(f[13], f[9])
    with requests.get(fyers_client.CASH_MASTER_URL, timeout=60, stream=True) as r:
        for line in r.iter_lines(decode_unicode=True):
            f = (line or "").split(",")
            if len(f) > 13 and f[9].endswith("-EQ") and f[13] in fut:
                eq[f[13]] = (f[9], float(f[4]))
    return {fut[u]: {"underlying": u, "spot": eq[u][0], "spot_tick": eq[u][1]} for u in fut if u in eq}


class DryBot:
    def __init__(self, client, uni, d):
        self.client, self.universe, self.alert_seen, self.sent = client, uni, set(), []
        self.alerts = alerts.Alerts(self.sent.append, d, "nse", Path(d) / "s.json", 8,
                                    short=lambda s: s.replace("NSE:", "").replace("-EQ", ""))

    def tick(self):
        pass


def main():
    c = FyersClient()
    if not c.token_valid():
        raise SystemExit("Fyers token not valid")
    uni = universe()
    print(f"spot universe: {len(uni)} F&O stocks")
    b = DryBot(c, uni, config.DATA_DIR)
    s = spot_alerts.SpotScan(b)
    now = now_ist()
    t0 = time.time()
    s.refresh(now)
    print(f"refresh: {len(s.ranges)} 1H ranges, {sum(a['side'] == 'SHORT' for a in s.arms.values())} short / "
          f"{sum(a['side'] == 'LONG' for a in s.arms.values())} long armed ({time.time() - t0:.0f} s)")
    for side in ("SHORT", "LONG"):
        s.triggers(now, side)
    b15 = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
    opens = {}
    for sym in s.ranges:
        df = c.history(sym, 15, days=1)
        row = df[df["ts"] == b15] if not df.empty else df
        if not row.empty:
            opens[sym] = float(row["open"].iloc[0])
    s.opens = {b15: opens}
    s.breakouts(now_ist(), b15)
    b.alerts.flush(force=True)
    rows = list(csv.DictReader(open(config.DATA_DIR / "alerts.csv"))) if (config.DATA_DIR / "alerts.csv").exists() else []
    print(f"\n{len(rows)} alert(s) at {now:%H:%M} IST (15m candle {b15:%H:%M}):")
    for r in rows:
        print(f"  {r['strategy']:12} {r['side']:5} {r['symbol'].replace('NSE:', ''):16} entry {float(r['entry']):>9,.2f} "
              f"stop {float(r['stop']):>9,.2f} ({r['stop_pct']}%) target {r['target'] or 'none (trail)':>9} | {r['size_note']}")
    if b.sent:
        print("\nTelegram text (not sent):\n" + b.sent[0][:900])


if __name__ == "__main__":
    main()

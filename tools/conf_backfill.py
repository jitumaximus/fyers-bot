#!/usr/bin/env python3
"""Backfill the alert confidence score (16 Dec 2026) for every alert in alerts.csv, as it would have been at alert
time (confidence.backfill: only outcomes resolved before each alert; breadth from the alerts of the same minute).
Same file in fyers-bot and binance-bot.

    python tools/conf_backfill.py nse ~/fyers_bot/data            # dry run: summary, writes ./alerts_nse.csv.conf
    python tools/conf_backfill.py crypto ~/binance-bot --apply     # replaces alerts.csv (backup alerts.csv.bak-conf)

Market direction at each alert: NSE: NIFTY 50 (last closed 1m candle) vs the day's 09:15 open (Fyers history, the
bot's token, read only); crypto: BTCUSDT last closed 5m candle vs the 5m candle 24 h earlier (public fapi klines).
Run --apply only while the bot is stopped (the bot appends to alerts.csv)."""
import bisect
import csv
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import alerts  # noqa: E402
import confidence as C  # noqa: E402


def ts(x):
    return datetime.fromisoformat(x).timestamp()


def nse_direction(rows):
    import fyers_client
    fyers_client.TOKEN_FILE = Path.home() / "fyers_bot" / "data" / "token.json"
    client = fyers_client.FyersClient()
    days = sorted({r["time"][:10] for r in rows})
    first = datetime.fromisoformat(days[0] + "T00:00:00+05:30")
    df = client.history("NSE:NIFTY50-INDEX", 1, days=(datetime.now(C.IST) - first).days + 2)
    by_day = {}
    for _, c in df.iterrows():
        by_day.setdefault(c["ts"].strftime("%Y-%m-%d"), []).append((c["ts"].timestamp(), float(c["open"]),
                                                                     float(c["close"])))

    def f(r):
        cs = sorted(by_day.get(r["time"][:10]) or [])
        if not cs:
            return ""
        t = ts(r["time"])
        closed = [c for c in cs if c[0] + 60 <= t]
        px = closed[-1][2] if closed else cs[0][1]
        return "up" if px >= cs[0][1] else "down"
    return f


def crypto_direction(rows):
    import requests
    t0 = int(min(ts(r["time"]) for r in rows)) - 86400 - 1200
    t1 = int(max(ts(r["time"]) for r in rows)) + 300
    ks, t = [], t0 * 1000
    while t < t1 * 1000:
        d = requests.get("https://fapi.binance.com/fapi/v1/klines", params={"symbol": "BTCUSDT", "interval": "5m",
                         "startTime": t, "limit": 1500}, timeout=30).json()
        if not d:
            break
        ks += [(int(k[0]) // 1000, float(k[1]), float(k[4])) for k in d]
        t = int(d[-1][0]) + 300_000
    starts = [k[0] for k in ks]

    def f(r):
        t = ts(r["time"])
        i = bisect.bisect_right(starts, t - 300) - 1          # last 5m candle closed by t
        j = bisect.bisect_left(starts, t - 86400 - 300)       # the candle around 24 h earlier
        if i < 0 or j >= len(ks) or j > i:
            return ""
        return "up" if ks[i][2] >= ks[j][1] else "down"
    return f


def main():
    market, d = sys.argv[1], Path(os.path.expanduser(sys.argv[2]))
    apply = "--apply" in sys.argv
    rows = C.read_rows(d / "alerts.csv")
    outs = C.read_rows(d / "alert_outcomes.csv")
    if not rows:
        raise SystemExit("no alerts")
    direction = (nse_direction if market == "nse" else crypto_direction)(rows)
    res = C.backfill(market, rows, outs, direction)
    lv = Counter(r["conf_level"] for r in res)
    print(f"{market}: {len(res)} alerts, {len(outs)} outcome rows "
          f"({sum(o.get('status') in C.FINAL for o in outs)} resolved); levels {dict(lv)}; "
          f"direction {dict(Counter(r['mkt_dir'] for r in res))}")
    for r in res[-3:]:
        print(f"  {r['time']} {r['strategy']:13} {r['side']:5} {r['symbol']:22} breadth {r['breadth']:>2} "
              f"{r['mkt_dir']:4} -> {C.label(r)}")
    out = d / "alerts.csv.tmp" if apply else Path(f"alerts_{market}.csv.conf").resolve()
    with open(out, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=alerts.ALERT_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(res)
    if apply:
        os.replace(d / "alerts.csv", d / "alerts.csv.bak-conf")
        os.replace(out, d / "alerts.csv")
        print(f"alerts.csv replaced (old file: alerts.csv.bak-conf)")
    else:
        print(f"dry run: {out}")


if __name__ == "__main__":
    main()

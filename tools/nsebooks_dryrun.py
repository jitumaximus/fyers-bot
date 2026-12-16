#!/usr/bin/env python3
"""Dry run of the four nsebooks books on one past day (Fyers history, the bot's token, read only; no orders, no state
written). Uses nsebooks' own rule functions; candles stand in for the live snapshots / quotes:
  BIG GAP SHORT  the futures' quote open / previous close (run the evening of that day) or 5m candles; entry level =
                 the 09:15 5m close; stop +2%; result to the stop (5m highs) or the 15:10 candle close
  SNAP-BACK 3%   F&O cash 5m closes 09:25-14:15; signal at a close, entry at the next close; 1% stop on 5m
                 highs / lows, 60-min exit; max 2 open
  FLAGS          futures 1H candles (6 days) -> setups whose flag ends that day; 14th-minute checks on 1m candles
                 (LTP = the close of the minute before the check); levels and size; result to that day's close
Sizes from the Fyers margin API now. Charges: trader.charges / equity_charges.

    python tools/nsebooks_dryrun.py 2026-12-15"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402
import fyers_client  # noqa: E402
import nsebooks as N  # noqa: E402
import trader as T  # noqa: E402

IST = fyers_client.IST


def candles(client, sym, tf, days, day):
    df = client.history(sym, tf, days)
    out = {r.ts.to_pydatetime(): {"ts": r.ts.to_pydatetime(), "open": float(r.open), "high": float(r.high),
                                  "low": float(r.low), "close": float(r.close)}
           for r in df.itertuples() if r.ts.date() <= day}
    if len(out) < len(df[df.ts.dt.date <= day]):
        DUPS[0] += 1
    return [out[k] for k in sorted(out)]


DUPS = [0]


def margin(client, s, qty, side):
    try:
        return client.margin(s, qty, side)
    except Exception as e:  # noqa: BLE001
        print(f"    (margin API: {str(e)[:60]})")
        return None


def light_universe(day):
    """The bot's universe (fyers_client.select_contracts rules: stock futures of the target month, index futures
    out) read line by line from the symbol master (pandas would need ~200 MB); spot = NSE:<UNDERLYING>-EQ."""
    import requests
    y, m = fyers_client.target_month(day)
    best = {}
    with requests.get(fyers_client.SYMBOL_MASTER_URL, timeout=60, stream=True) as r:
        for line in r.iter_lines(decode_unicode=True):
            f = (line or "").split(",")
            if len(f) < 17 or f[16] != "XX" or not f[9].endswith("FUT") or f[2] != config.STOCK_FUTURE_TYPE:
                continue
            if f[13].upper() in config.EXCLUDE_INDEX_FUTURES:
                continue
            exp = datetime.fromtimestamp(int(f[8]), IST).date()
            if exp.year == y and exp.month == m and exp >= day and (f[13] not in best or exp < best[f[13]][0]):
                best[f[13]] = (exp, f[9], int(float(f[3])), float(f[4]))
    return {sym: {"underlying": u, "future": sym, "lot": lot, "fut_tick": tick, "tick": tick, "expiry": exp,
                  "spot": f"NSE:{u}-EQ", "spot_tick": 0.05} for u, (exp, sym, lot, tick) in best.items()}


def main():
    day = datetime.fromisoformat(sys.argv[1]).date()
    fyers_client.TOKEN_FILE = Path.home() / "fyers_bot" / "data" / "token.json"
    c = fyers_client.FyersClient()
    uni = light_universe(day)
    print(f"{day}: {len(uni)} F&O stock futures in the universe")
    back = (datetime.now(IST).date() - day).days + 2

    # ---------------- BIG GAP SHORT ----------------
    print("\n=== BIG GAP SHORT ===")
    q = c.quotes(list(uni))
    sig, med, n = N.gap_signals(q)
    print(f"09:20: {n} futures, median gap {med * 100:+.3f}%; relative <= -8%: {len(sig)}")
    worst = sorted(((s, r) for s, r in N.relative({s: float(v['open_price']) / float(v['prev_close_price']) - 1
                                                   for s, v in q.items() if v.get('prev_close_price')})[0].items()),
                   key=lambda x: x[1])[:5]
    print("  most negative relative gaps:", ", ".join(f"{s.replace('NSE:', '')} {r * 100:+.2f}%" for s, r in worst))
    take = sig[:config.GAP_MAX]
    for s, r, g in take:
        u = uni[s]
        cs = [x for x in candles(c, s, 5, back, day) if x["ts"].date() == day]
        e = cs[0]["close"]
        stop = N.tick_round(e * (1 + config.GAP_STOP), u["fut_tick"], "up")
        per = margin(c, s, u["lot"], "SHORT") or 1e12
        lots = int(250000 / len(take) // per)
        hit = next((x for x in cs[1:] if x["high"] >= stop and x["ts"].strftime("%H:%M") < "15:15"), None)
        xp = stop if hit else next(x["close"] for x in cs if x["ts"].strftime("%H:%M") == "15:10")
        qty = lots * u["lot"]
        ch = T.charges("SHORT", e, xp, qty)
        print(f"  SHORT {s} gap {g * 100:+.2f}% rel {r * 100:+.2f}%: entry {e} stop {stop}, {lots} lot(s) x {u['lot']} "
              f"(1-lot margin Rs {per:,.0f}) -> {'stop' if hit else '15:15'} {xp}: gross Rs {(e - xp) * qty:,.0f}, "
              f"charges Rs {ch['total_charges']:,.0f}")
    if not sig:
        print("  no signal on this day")

    # ---------------- SNAP-BACK 3% ----------------
    print("\n=== SNAP-BACK 3% ===")
    spots = {u["spot"]: u for u in uni.values() if u.get("spot")}
    closes, bars = {}, {}
    for i, s in enumerate(spots):
        cs = [x for x in candles(c, s, 5, back, day) if x["ts"].date() == day]
        bars[s] = {x["ts"].strftime("%H:%M"): x for x in cs}
        for x in cs:
            closes.setdefault((x["ts"] + timedelta(minutes=5)).strftime("%H:%M"), {})[s] = x["close"]
    times = sorted(t for t in closes if "09:25" <= t <= "14:15")
    open_, pending, n_sig, taken = [], [], 0, []
    for t in times:
        now = datetime.combine(day, datetime.strptime(t, "%H:%M").time(), IST)
        open_ = [p for p in open_ if p["exit_t"] > now]
        for sg in pending:
            px = closes[t].get(sg["sym"])
            if len(open_) >= config.SNAP_MAX_OPEN or any(p["sym"] == sg["sym"] for p in open_) or not px:
                print(f"    {t} {sg['sym']} {sg['side']} skipped ({'2 open' if len(open_) >= 2 else 'busy / no price'})")
                continue
            qty = int(250000 // px)
            stop = N.tick_round(px * (1 - config.SNAP_STOP), 0.05, "down") if sg["side"] == "LONG" else \
                N.tick_round(px * (1 + config.SNAP_STOP), 0.05, "up")
            p = {"sym": sg["sym"], "side": sg["side"], "entry": px, "stop": stop, "qty": qty, "t": now,
                 "exit_t": now + timedelta(minutes=60)}
            # result: 1% stop on the next 5m bars, else the close 60 min later
            xp, why = None, "60 min"
            for k in range(1, 13):
                bt = (now + timedelta(minutes=5 * (k - 1))).strftime("%H:%M")
                b = bars[sg["sym"]].get(bt)
                if not b:
                    continue
                if (sg["side"] == "LONG" and b["low"] <= stop) or (sg["side"] == "SHORT" and b["high"] >= stop):
                    xp, why, p["exit_t"] = stop, "stop", now + timedelta(minutes=5 * k)
                    break
            if xp is None:
                xp = closes.get((now + timedelta(minutes=60)).strftime("%H:%M"), {}).get(sg["sym"], px)
            p.update(exit=xp, why=why)
            open_.append(p)
            taken.append(p)
        pending = []
        if config.SNAP_FROM.strftime("%H:%M") <= t <= config.SNAP_TO.strftime("%H:%M"):
            prev = closes.get((datetime.strptime(t, "%H:%M") - timedelta(minutes=15)).strftime("%H:%M"))
            if prev:
                sig, med, n = N.snap_signals(closes[t], prev)
                for s, r, ret in sig:
                    n_sig += 1
                    side = "LONG" if r < 0 else "SHORT"
                    print(f"  {t} signal {s} 15-min {ret * 100:+.2f}% vs median {med * 100:+.2f}% (rel {r * 100:+.2f}%)"
                          f" -> {side} at the next close")
                    pending.append({"sym": s, "side": side})
    best = []
    for t in times:
        prev = closes.get((datetime.strptime(t, "%H:%M") - timedelta(minutes=15)).strftime("%H:%M"))
        if prev and config.SNAP_FROM.strftime("%H:%M") <= t <= config.SNAP_TO.strftime("%H:%M"):
            sg, med, n = N.snap_signals(closes[t], prev, thr=0.0)
            best += [(abs(r), t, s, r, n) for s, r, _ in sg[:1]]
    best.sort(reverse=True)
    print(f"  {len(bars)} cash listings, {len(times)} closes 09:25-14:15; largest relative 15-min moves of the day: "
          + ", ".join(f"{t} {s.replace('NSE:', '')} {r * 100:+.2f}% (n={n})" for _, t, s, r, n in best[:4]))
    print(f"  {n_sig} signal(s), {len(taken)} trade(s):")
    for p in taken:
        ch = T.equity_charges(p["side"], p["entry"], p["exit"], p["qty"])
        g = (p["exit"] - p["entry"]) * p["qty"] * (1 if p["side"] == "LONG" else -1)
        print(f"    {p['t']:%H:%M} {p['side']} {p['sym']} {p['qty']} sh @ {p['entry']} stop {p['stop']} -> "
              f"{p['why']} {p['exit']}: gross Rs {g:,.0f}, charges Rs {ch['total_charges']:,.0f}, net Rs "
              f"{g - ch['total_charges']:,.0f}")

    # ---------------- FLAGS ----------------
    print("\n=== BULL / BEAR FLAG MIDLINE ===")
    setups = []
    for s in uni:
        hs = [x for x in candles(c, s, 60, back + 6, day)]
        for k in range(len(hs)):
            if hs[k]["ts"].date() != day:
                continue
            f = N.find_flag(hs, k)
            if f:
                f["symbol"] = s
                setups.append(f)
    print(f"  ({DUPS[0]} candle series had repeated timestamps, counted once)")
    print(f"  {len(setups)} flag setup(s) completed on {day} (window start before 15:00: "
          f"{sum(datetime.fromisoformat(f['start']).time() < config.FLAG_LAST_ENTRY for f in setups)})")
    for f in setups:
        s, u = f["symbol"], uni[f["symbol"]]
        st, en = datetime.fromisoformat(f["start"]), datetime.fromisoformat(f["end"])
        line = (f"  {N.FLAG_BOOK[f['side']]:17} {s} pole {f['pole_pct']:+.2f}% ({f['pole_start'][5:16]}..{f['pole_end'][11:16]}) "
                f"flag {f['flag_low']}-{f['flag_high']} mid {f['mid']} window {f['start'][11:16]}-{f['end'][11:16]}")
        if st.time() >= config.FLAG_LAST_ENTRY:
            print(line + " -> no check before 15:00")
            continue
        m1 = [x for x in candles(c, s, 1, back, day) if x["ts"].date() == day]
        res, out = "expired", ""
        t = st
        while t < en and t.time() < config.FLAG_LAST_ENTRY:
            if N.is_check_minute(t):
                chk = t.replace(second=3)
                seen = [x for x in m1 if x["ts"] < t]
                if seen:
                    ltp = seen[-1]["close"]
                    r, info = N.flag_entry(f, seen, chk, ltp)
                    if r == "cancel":
                        res, out = "cancelled", f" at {t:%H:%M} (beyond the flag: {info['beyond']})"
                        break
                    if r == "enter":
                        stop = N.flag_stop(f["side"], ltp, info["candle_low"], info["candle_high"], u["fut_tick"])
                        per = margin(c, s, u["lot"], f["side"]) or 0
                        last = m1[-1]["close"]
                        sgn = 1 if f["side"] == "LONG" else -1
                        rest = [x for x in m1 if x["ts"] >= t]
                        hit = next((x for x in rest if (sgn > 0 and x["low"] <= stop) or (sgn < 0 and x["high"] >= stop)), None)
                        ch = T.charges(f["side"], ltp, stop if hit else last, u["lot"])
                        res = "ENTER"
                        out = (f" at {t:%H:%M}:03: {f['side']} 1 lot ({u['lot']}) @ {ltp}, candle "
                               f"{'low' if sgn > 0 else 'high'} {info['candle_low'] if sgn > 0 else info['candle_high']} -> stop {stop} "
                               f"({abs(ltp - stop) / ltp * 100:.2f}%), 1-lot margin Rs {per:,.0f}; "
                               + (f"stopped {hit['ts']:%H:%M}" if hit else f"open at the close {last} (held to 15:15 next day)")
                               + f"; charges if closed there Rs {ch['total_charges']:,.0f}")
                        break
            t += timedelta(minutes=1)
        print(line + f" -> {res}{out}")


if __name__ == "__main__":
    main()

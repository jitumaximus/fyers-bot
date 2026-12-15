#!/usr/bin/env python3
"""NIFTY STRADDLE dry run on a day's data (15 Dec 2026). No orders, nothing of the live bot written.
    venv/bin/python tools/straddle_dryrun.py [YYYY-MM-DD]
Shows the days-to-expiry table for the next 2 weeks, the day's rule, Rule A (09:20) and Rule B (10:00-13:30) on the
index candles, the strike, both premiums (the options' 09:15 / trigger 5m closes), margin per lot and lots."""
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402

LIVE = Path.home() / "fyers_bot" / "data"
config.DATA_DIR = Path(tempfile.mkdtemp())
import fyers_client  # noqa: E402
import straddle as S  # noqa: E402
from fyers_client import IST, FyersClient  # noqa: E402

fyers_client.TOKEN_FILE = LIVE / "token.json"
if not config.FYERS_APP_ID:                          # run from ~/work: the bot's app id (never printed)
    import os
    from dotenv import load_dotenv
    load_dotenv(LIVE.parent / ".env")
    config.FYERS_APP_ID = os.getenv("FYERS_APP_ID", "")


def main():
    day = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else datetime.now(IST).date()
    c = FyersClient()
    if not c.token_valid():
        raise SystemExit("Fyers token not valid")
    s = S.Straddle(type("B", (), {"client": c, "tg": None, "alerts": None})())
    print("days to expiry, next 2 weeks (expiry = the nearest NIFTY weekly on or after the day; holidays from config):")
    d = day
    for _ in range(15):
        if S.trading_day(d):
            s.load_chain(d)
            dte = S.days_to_expiry(d, s.expiry)
            print(f"  {d:%a %d %b}: expiry {s.expiry:%a %d %b}, {dte} trading day(s) -> rule {'A' if dte <= 1 else 'B'}")
        else:
            print(f"  {d:%a %d %b}: {'holiday' if d.weekday() < 5 else 'weekend'}")
        d += timedelta(days=1)
    s.master_day = None
    s.load_chain(day)
    dte = S.days_to_expiry(day, s.expiry)
    rule = "A" if dte <= 1 else "B"
    df = c.history(config.STRADDLE_INDEX, 5, days=(datetime.now(IST).date() - day).days + 1)
    cs = [{"ts": r.ts.to_pydatetime(), "open": float(r.open), "high": float(r.high), "low": float(r.low),
           "close": float(r.close)} for r in df.itertuples() if r.ts.date() == day]
    print(f"\n{day:%a %d %b %Y}: expiry {s.expiry} ({dte} trading day(s)) -> rule {rule}; lot {s.lot}; "
          f"{len(cs)} index 5m candles, open {cs[0]['open']:.2f}")
    picks = []
    a = cs[0]
    picks.append(("A", a["ts"], a["close"], 0.5, "09:20"))
    trig = None
    for i in range(len(cs)):
        end = cs[i]["ts"] + timedelta(minutes=5)
        if not (config.STRADDLE_B_FROM <= end.time() <= config.STRADDLE_B_TO):
            continue
        ok, mv, rg = S.rule_b_trigger(cs, i)
        if ok:
            trig = (cs[i], mv, rg, end)
            break
    if trig:
        picks.append(("B", trig[0]["ts"], trig[0]["close"], 0.3, trig[3].strftime("%H:%M")))
        print(f"rule B (for information{'' if rule == 'B' else ', not used on a rule A day'}): triggers at "
              f"{trig[3]:%H:%M}, move {trig[1] * 100:.2f}% from the open, 60-min range {trig[2] * 100:.3f}%")
    else:
        best = max(((S.rule_b_trigger(cs, i), cs[i]["ts"] + timedelta(minutes=5)) for i in range(len(cs))
                    if config.STRADDLE_B_FROM <= (cs[i]["ts"] + timedelta(minutes=5)).time() <= config.STRADDLE_B_TO),
                   key=lambda x: (x[0][1] or 0))
        print(f"rule B: no trigger 10:00-13:30 (largest move {best[0][1] * 100:.2f}% at {best[1]:%H:%M}, its 60-min "
              f"range {best[0][2] * 100:.3f}%)")
    for r, ts, close, sl, at in picks:
        if r != rule and r == "A":
            continue
        k = S.atm(close)
        ce, pe = s.chain.get((k, "CE")), s.chain.get((k, "PE"))
        prem = {}
        for typ, sym in (("CE", ce), ("PE", pe)):
            h = c.history(sym, 5, days=(datetime.now(IST).date() - day).days + 1)
            row = h[h["ts"] == ts] if not h.empty else h
            prem[typ] = float(row["close"].iloc[0]) if not row.empty else None
        try:
            m = c.margin_basket([(ce, s.lot, "SHORT"), (pe, s.lot, "SHORT")])
            mtxt = f"Rs {m:,.0f}/lot (now) -> lots = floor(3,00,000 / {m:,.0f}) = {int(300000 // m)}"
        except Exception as e:  # noqa: BLE001
            mtxt = f"margin lookup failed now: {str(e)[:80]}"
        print(f"\nrule {r} at {at}: index close {close:.2f} -> ATM {k}: {ce} / {pe}")
        print(f"  premiums (5m close at entry): CE {prem['CE']} / PE {prem['PE']} -> stops +{sl * 100:.0f}%: "
              f"{S.tick_up(prem['CE'] * (1 + sl)) if prem['CE'] else '-'} / "
              f"{S.tick_up(prem['PE'] * (1 + sl)) if prem['PE'] else '-'}")
        print(f"  margin: {mtxt}")


if __name__ == "__main__":
    main()

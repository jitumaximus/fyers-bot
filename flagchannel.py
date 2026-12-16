"""15-minute flag CHANNEL detection (16 Dec 2026). Pure functions, no I/O: used by nsebooks (BULL / BEAR FLAG MIDLINE)
and by trading-lab scripts/stock_flag_channel.py, so the bot and the backtest run the same rule.

Candles: today's completed 15m candles of one future, 09:15-based, in time order: [{"open","high","low","close"}, ...]
(extra keys such as "ts" are ignored). Pole and flag must be in the same session.

Pole: a run of 1-12 candles (up to 3 hours) ending at candle P, close of P vs the open of the run's first candle
  >= +2% (bull) / <= -2% (bear), the shortest such run. P holds the run's highest high (bull) / lowest low (bear),
  and every later candle stays below that top (bull) / above that bottom (bear).
Flag: the candles after P (4..16 of them, 1-4 hours). They must stay inside 50% of the pole (bull: every low >=
  top - 50% of the pole height). Channel: a least-squares line through the candles' (high + low) / 2, shifted up to
  touch the highest high (upper line) and down to the lowest low (lower line); the two lines are parallel.
  Midline = halfway between them. Bull: the channel slopes down or is flat (slope <= 0); bear: up or flat.
Touch and bounce of the midline (tolerance = 10% of the channel width):
  from above: open and close above the midline, low <= midline + tol (bull support);
  from below: open and close below the midline, high >= midline - tol.
  Touches in consecutive candles count once. The flag is READY with >= 2 touches.
Dead: a candle closes more than the tolerance above the channel's upper line or below its lower line as fitted on
  the candles before it (with >= 4 of them), or the flag passes the top / the 50% level, or more than 16 flag candles.
Entry (bull; bear mirrored), in the forming 15m candle: flag READY, the candle opened above midline - tol, its low so
  far <= midline + tol, and the price now is above the midline and below the upper line (the midline and upper line
  projected to this candle)."""

POLE = 0.02
MAX_POLE = 12
RETRACE = 0.5
MIN_FLAG = 4
MAX_FLAG = 16
TOL = 0.10
MIN_TOUCHES = 2


def fit(cs):
    """Parallel channel on candles cs (x = 0..n-1): {"a","b","up","dn"}; the midline at x is a + b*x + (up+dn)/2."""
    n = len(cs)
    xs = range(n)
    ys = [(c["high"] + c["low"]) / 2 for c in cs]
    mx, my = (n - 1) / 2, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0.0
    a = my - b * mx
    up = max(c["high"] - (a + b * x) for x, c in zip(xs, cs))
    dn = min(c["low"] - (a + b * x) for x, c in zip(xs, cs))
    return {"a": a, "b": b, "up": up, "dn": dn}


def lines(ch, x):
    """(lower, mid, upper) at x."""
    base = ch["a"] + ch["b"] * x
    return base + ch["dn"], base + (ch["up"] + ch["dn"]) / 2, base + ch["up"]


def touches(cs, ch, tol):
    """Number of separate midline touch-and-bounces (consecutive touching candles count once)."""
    n, prev = 0, False
    for x, c in enumerate(cs):
        _, mid, _ = lines(ch, x)
        hit = ((c["open"] > mid and c["close"] > mid and c["low"] <= mid + tol)
               or (c["open"] < mid and c["close"] < mid and c["high"] >= mid - tol))
        if hit and not prev:
            n += 1
        prev = hit
    return n


def _pole(cs, pe, side, pole):
    """Shortest 1..MAX_POLE run ending at pe moving >= POLE in `side` with pe holding the run's extreme."""
    for plen in range(1, MAX_POLE + 1):
        ps = pe - plen + 1
        if ps < 0:
            return None
        mv = cs[pe]["close"] / cs[ps]["open"] - 1
        if (side == "LONG" and mv < pole) or (side == "SHORT" and mv > -pole):
            continue
        run = cs[ps:pe + 1]
        if side == "LONG":
            top = max(c["high"] for c in run)
            if cs[pe]["high"] < top:
                return None
        else:
            top = min(c["low"] for c in run)
            if cs[pe]["low"] > top:
                return None
        return {"ps": ps, "pe": pe, "pct": mv, "top": top, "height": abs(top - cs[ps]["open"])}
    return None


def find(cs, pole=None):
    """The flag on today's completed 15m candles cs, or None. Returns a dict with "status" in
    forming (fewer than MIN_FLAG flag candles, or not yet sloping the right way / not enough touches),
    ready (entry allowed in the next candle), dead (reason) and the pole / channel; "next" = the lines projected to
    the forming candle."""
    pole = POLE if pole is None else pole
    best = None
    last = len(cs) - 1
    for side in ("LONG", "SHORT"):
        for pe in range(last - 1, max(-1, last - MAX_FLAG - 1), -1):
            after = cs[pe + 1:]
            if side == "LONG" and any(c["high"] >= cs[pe]["high"] for c in after):
                continue
            if side == "SHORT" and any(c["low"] <= cs[pe]["low"] for c in after):
                continue
            p = _pole(cs, pe, side, pole)
            if p:
                if best is None or pe > best[1]["pe"]:
                    best = (side, p)
                break
    if not best:
        return None
    side, p = best
    flag = cs[p["pe"] + 1:]
    n = len(flag)
    long_ = side == "LONG"
    inval = p["top"] - RETRACE * p["height"] if long_ else p["top"] + RETRACE * p["height"]
    out = {"side": side, "pole_start": p["ps"], "pole_end": p["pe"], "pole_pct": round(p["pct"] * 100, 2),
           "top": p["top"], "inval": inval, "flag_n": n, "touches": 0, "status": "forming", "reason": ""}
    if n > MAX_FLAG:
        out.update(status="dead", reason="flag longer than 4 hours")
        return out
    if (long_ and min(c["low"] for c in flag) < inval) or (not long_ and max(c["high"] for c in flag) > inval):
        out.update(status="dead", reason="flag gave back more than 50% of the pole")
        return out
    for j in range(MIN_FLAG, n):
        ch = fit(flag[:j])
        lo, _, hi = lines(ch, j)
        m = TOL * (ch["up"] - ch["dn"])
        if flag[j]["close"] > hi + m or flag[j]["close"] < lo - m:
            out.update(status="dead", reason=f"candle {j + 1} of the flag closed {'above' if flag[j]['close'] > hi else 'below'} the channel")
            return out
    if n < MIN_FLAG:
        return out
    ch = fit(flag)
    tol = TOL * (ch["up"] - ch["dn"])
    t = touches(flag, ch, tol)
    lo, mid, hi = lines(ch, n)
    out.update(channel=ch, tol=tol, touches=t, slope=ch["b"],
               next={"lower": lo, "mid": mid, "upper": hi})
    if (long_ and ch["b"] > 0) or (not long_ and ch["b"] < 0):
        out["reason"] = "channel slopes the wrong way"
        return out
    if t < MIN_TOUCHES:
        out["reason"] = f"{t} midline touch(es), need {MIN_TOUCHES}"
        return out
    out["status"] = "ready"
    return out


def entry(setup, cur_open, cur_low, cur_high, ltp):
    """In the forming candle after a READY flag: True when the price touched the projected midline and bounced."""
    if not setup or setup.get("status") != "ready":
        return False
    nx, tol = setup["next"], setup["tol"]
    if setup["side"] == "LONG":
        return (cur_open > nx["mid"] - tol and cur_low <= nx["mid"] + tol and nx["mid"] < ltp < nx["upper"]
                and cur_high < setup["top"])
    return (cur_open < nx["mid"] + tol and cur_high >= nx["mid"] - tol and nx["lower"] < ltp < nx["mid"]
            and cur_low > setup["top"])

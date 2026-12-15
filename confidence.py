"""Alert confidence score from LIVE alert outcomes only (16 Dec 2026). Shared by fyers-bot and binance-bot (same file).

For a new alert, at alert time, only alerts whose would-be trade (alert_outcomes.csv) was RESOLVED before that time
count (no look-ahead). One pool per market (nse / crypto).

Similar alerts = same strategy + side, plus bands:
  time of day (IST)  NSE 09:15-10:30 / 10:30-12:00 / 12:00-13:30 / 13:30-15:30;
                     crypto 05:30-13:30 / 13:30-18:30 / 18:30-02:30 / 02:30-05:30
  stop distance      <0.5% / 0.5-1% / 1-1.5% / >1.5%
  market direction   NIFTY 50 vs the day's open (NSE) / BTCUSDT vs 24 h ago (crypto): up / down
  breadth            other same-strategy, same-side alerts in the same scan: 0 / 1-4 / 5+
Level: the most specific with >= MIN_N resolved alerts: L1 all bands; L2 strategy+side+time+stop; L3 strategy+side.
L3 < MIN_N: no score ("Warming up (n=X)").
Expected R = group average R, shrunk toward this symbol's own average live R in this strategy:
  exp = (1 - w) x group + w x symbol, w = n_symbol / (n_symbol + K).
Score 0-100 = percentile of exp among all earlier scored alerts of the market (half credit for ties; 50 if none yet).

alerts.csv columns written for every alert: mkt_dir, breadth, conf, exp_r, conf_level, conf_n, sym_w."""
import csv
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
FINAL = ("target", "stop", "breakeven", "trail", "time")
MIN_N, THIN_N, K = 30, 60, 30
CONF_COLS = ["mkt_dir", "breadth", "conf", "exp_r", "conf_level", "conf_n", "sym_w"]


def _ts(x):
    try:
        return datetime.fromisoformat(x).timestamp() if isinstance(x, str) else float(x)
    except (TypeError, ValueError):
        return None


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def time_band(market, ts):
    t = datetime.fromtimestamp(ts, IST)
    m = t.hour * 60 + t.minute
    if market == "nse":
        return "09:15-10:30" if m < 630 else "10:30-12:00" if m < 720 else "12:00-13:30" if m < 810 else "13:30-15:30"
    if 330 <= m < 810:
        return "05:30-13:30"
    if 810 <= m < 1110:
        return "13:30-18:30"
    return "02:30-05:30" if 150 <= m < 330 else "18:30-02:30"


def stop_band(stop_pct):
    s = _f(stop_pct)
    if s is None:
        return ""
    return "<0.5%" if s < 0.5 else "0.5-1%" if s < 1 else "1-1.5%" if s < 1.5 else ">1.5%"


def breadth_band(n):
    n = int(_f(n) or 0)
    return "0" if n <= 0 else "1-4" if n <= 4 else "5+"


def scan_breadth(rows):
    """{id: other same-strategy, same-side alerts of the same scan (same minute)} for a list of alert dicts."""
    key = lambda r: (r["strategy"], r["side"], str(r["time"])[:16])  # noqa: E731
    cnt = {}
    for r in rows:
        cnt[key(r)] = cnt.get(key(r), 0) + 1
    return {r["id"]: cnt[key(r)] - 1 for r in rows}


def label(row):
    """Card / Telegram line: "Confidence 68 · exp +0.25R · n=340 (L2)" [+ " · thin data"] or "Warming up (n=X)"."""
    lvl, n = row.get("conf_level") or "", int(_f(row.get("conf_n")) or 0)
    if lvl in ("L1", "L2", "L3") and str(row.get("conf", "")) != "":
        return (f"Confidence {int(float(row['conf']))} · exp {float(row['exp_r']):+.2f}R · n={n} ({lvl})"
                + (" · thin data" if n < THIN_N else ""))
    return f"Warming up (n={n})" if lvl == "warm" else ""


class Confidence:
    def __init__(self, market, alert_rows=()):
        """alert_rows: the alerts.csv rows so far (their stored bands and scores are the history)."""
        self.market = market
        self.hist = {}                  # id -> {ts, strategy, side, symbol, tb, sb, dir, bb}
        self.scored = []                # (ts, exp_r) of scored alerts
        for r in alert_rows:
            self.remember(r)

    def remember(self, r):
        ts = _ts(r.get("time"))
        if ts is None:
            return
        self.hist[r["id"]] = {"ts": ts, "strategy": r.get("strategy"), "side": r.get("side"), "symbol": r.get("symbol"),
                              "tb": time_band(self.market, ts), "sb": stop_band(r.get("stop_pct")),
                              "dir": r.get("mkt_dir") or "", "bb": breadth_band(r.get("breadth"))}
        e = _f(r.get("exp_r"))
        if e is not None and r.get("conf_level") in ("L1", "L2", "L3"):
            self.scored.append((ts, e))

    def score(self, a, outcomes):
        """a: alert dict (id, time, strategy, side, symbol, stop_pct, mkt_dir, breadth). outcomes: alert_outcomes rows
        (dicts with id, status, exit_time, r). Returns the CONF_COLS values (as written to alerts.csv) and
        remembers a for later alerts."""
        ts = _ts(a.get("time"))
        me = {"tb": time_band(self.market, ts), "sb": stop_band(a.get("stop_pct")), "dir": a.get("mkt_dir") or "",
              "bb": breadth_band(a.get("breadth"))}
        l1, l2, l3, sym = [], [], [], []
        for o in outcomes:
            if o.get("status") not in FINAL:
                continue
            h = self.hist.get(o.get("id"))
            r, xt = _f(o.get("r")), _ts(o.get("exit_time"))
            if not h or r is None or xt is None or xt >= ts or h["ts"] >= ts:
                continue
            if h["strategy"] == a["strategy"] and h["symbol"] == a["symbol"]:
                sym.append(r)
            if h["strategy"] != a["strategy"] or h["side"] != a["side"]:
                continue
            l3.append(r)
            if h["tb"] == me["tb"] and h["sb"] == me["sb"]:
                l2.append(r)
                if h["dir"] == me["dir"] and h["bb"] == me["bb"] and me["dir"]:
                    l1.append(r)
        out = {"mkt_dir": me["dir"], "breadth": int(_f(a.get("breadth")) or 0), "conf": "", "exp_r": "",
               "conf_level": "warm", "conf_n": len(l3), "sym_w": ""}
        for lvl, grp in (("L1", l1), ("L2", l2), ("L3", l3)):
            if len(grp) >= MIN_N:
                w = len(sym) / (len(sym) + K)
                exp = (1 - w) * (sum(grp) / len(grp)) + (w * sum(sym) / len(sym) if sym else 0.0)
                prior = [e for t, e in self.scored if t < ts]
                pct = 50.0 if not prior else \
                    100.0 * (sum(e < exp for e in prior) + 0.5 * sum(e == exp for e in prior)) / len(prior)
                out.update(conf=int(round(pct)), exp_r=round(exp, 3), conf_level=lvl, conf_n=len(grp),
                           sym_w=round(w, 3))
                break
        self.remember({**a, **out, "time": a.get("time")})
        return out


def backfill(market, alert_rows, outcome_rows, direction):
    """Scores for every alert in alert_rows (alerts.csv dicts), in time order, as they would have been at alert time.
    direction(row) -> "up" / "down" / "" (market direction at the alert's time). Returns new rows with CONF_COLS."""
    rows = sorted((dict(r) for r in alert_rows), key=lambda r: _ts(r.get("time")) or 0)
    br = scan_breadth(rows)
    conf = Confidence(market)
    for r in rows:
        r["breadth"], r["mkt_dir"] = br[r["id"]], direction(r)
        r.update(conf.score(r, outcome_rows))
    return rows


def read_rows(path):
    try:
        with open(path, newline="") as fh:
            return list(csv.DictReader(fh))
    except FileNotFoundError:
        return []

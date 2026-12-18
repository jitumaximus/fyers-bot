"""All settings in one place. Secrets come from the .env file."""
import os
from datetime import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")


def _bool(name, default):
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


# ---------- Credentials (.env) ----------
FYERS_APP_ID = os.getenv("FYERS_APP_ID", "")          # e.g. ABCD1234-100
FYERS_SECRET = os.getenv("FYERS_SECRET", "")
FYERS_REDIRECT_URI = os.getenv("FYERS_REDIRECT_URI", "")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# ---------- Mode ----------
PAPER_MODE = _bool("PAPER_MODE", True)                # True = simulated fills, no real orders
STARTING_CAPITAL = float(os.getenv("STARTING_CAPITAL", "250000"))

# ---------- Universe ----------
# SIGNAL_SOURCE = FUTURES: signals, RSI, EMA, stops, targets and the order-book check all use the FUTURE's own
#                 price (like the first version). SPOT: scan the stock's cash price and trade only its future.
SIGNAL_SOURCE = os.getenv("SIGNAL_SOURCE", "FUTURES").strip().upper()
PRICE_LABEL = "Future" if SIGNAL_SOURCE == "FUTURES" else "Spot"
# ALL = every F&O underlying, or a comma list of underlyings, e.g. "RELIANCE,SBIN,NIFTY"
UNIVERSE = os.getenv("UNIVERSE", "ALL").strip().upper()
# 4 Dec 2026: stock futures only. Index futures are left out of every book, the 09:19:30 check and the standby list:
# every future the symbol master marks as an index future (instrument type 11, FUTIDX; stock futures are 13, FUTSTK)
# and every underlying named here (comma list in .env overrides; SENSEX / BANKEX are BSE, listed in case they appear)
EXCLUDE_INDEX_FUTURES = sorted({x.strip().upper() for x in os.getenv(
    "EXCLUDE_INDEX_FUTURES", "NIFTY,BANKNIFTY,FINNIFTY,MIDCPNIFTY,NIFTYNXT50,NIFTYFPI,SENSEX,BANKEX,SENSEX50"
).split(",") if x.strip()})
INDEX_UNDERLYINGS = set(EXCLUDE_INDEX_FUTURES)       # kept name (older code / scripts)
STOCK_FUTURE_TYPE = "13"                             # symbol master column 2: 13 = FUTSTK, 11 = FUTIDX
INCLUDE_INDICES = False                              # index futures were scanned until 4 Dec 2026 (INCLUDE_INDICES)
CONTRACT_SWITCH_DAY = 22   # before the 22nd trade the current month's future, from the 22nd the next month's

# ---------- Strategy ----------
ARM_TF = 120            # minutes: RSI arming candle (was 4H on Delta)
RSI_PERIOD = 14
RSI_OVERBOUGHT = 70     # closed 2H RSI above this arms SHORT (85 from 13-19 Nov 2026, back to 70)
SHORT_MIN_STOP_PCT = 0.005  # 2H RSI SHORT: stop at least 0.5% from entry
LONG_MIN_STOP_PCT = 0.005   # 2H RSI LONG: stop at least 0.5% from entry
# 2H RSI entry rule: "divergence" (since 19 Nov 2026) or "classic" (A green above EMA5 + B red / C1-C2).
# Divergence SHORT (5m): first peak = RED candle closing above EMA5 with its low above EMA5; within the next
#   RSI_DIV_SHORT_WINDOW_MIN a RED candle closes with a higher high and an RSI(14, 5m) at least RSI_DIV_MIN_RSI_DIFF
#   lower -> short at the next candle's open (if it opens below that red candle's body high); stop above its high.
# Divergence LONG (15m): first trough = GREEN candle with its high below EMA5; within RSI_DIV_LONG_WINDOW_MIN a GREEN
#   candle closes with a lower low and an RSI(14, 15m) at least RSI_DIV_MIN_RSI_DIFF higher -> long at the next open
#   (if above its body low); stop below its low.
RSI_ENTRY = "divergence"
RSI_DIV_SHORT_WINDOW_MIN = 45     # (30 until 20 Nov)
RSI_DIV_LONG_WINDOW_MIN = 120     # (75 until 20 Nov)
RSI_DIV_MIN_GAP = 2               # at least this many candles between the first and the second peak / dip
# The reference is the highest peak / lowest dip in the window. Since 23 Nov the first peak must be red (short) and
# the first dip green (long) (20-23 Nov: any colour).
RSI_DIV_MIN_RSI_DIFF = 3.0        # divergence counts only if the RSI differs by at least this many points (23 Nov)
RSI_ALWAYS_TRAIL = True     # 2H RSI trades: no fixed target, breakeven at 1R, trail from TRAIL_START_R (1H unchanged)
SHORT_COOLDOWN_MIN = 30 # 2H RSI SHORT: no new short on a stock until 30 min after its last short closed
RSI_OVERSOLD = 30       # closed 2H RSI below this arms LONG
SHORT_TF = 5            # short trigger timeframe
EMA_PERIOD = 5          # green candle's low must be above this EMA
LONG_TF = 15            # long trigger timeframe
BREAKOUT_TF = 60          # 1H consolidation candles
BREAKOUT_CANDLES = 3      # last 3 closed 1H candles of TODAY only...
BREAKOUT_RANGE_PCT = 0.01 # ...whose high-low range is within 1% of the low
BREAKOUT_CHECK_MINUTE = 12  # check the forming 15m candle at its 12th minute
# Opening check (23 Nov), once a day at 09:19:30, 4.5 min into the first 5m candle (09:15-09:20), before ENTRY_START:
# same 1H range (at the open: yesterday's last 3 closed 1H candles). Breakout: LTP > body high and the first 5m candle
# green so far (LTP > its open) -> LONG, stop 1 tick below that 5m candle's low (as of the check). Breakdown: LTP < body
# low and the 5m candle red so far -> SHORT, stop 1 tick above its high. The stop is fixed at entry, widened to at
# least OPEN_BO_MIN_STOP_PCT of the price (logged), still capped at MAX_LOSS_PCT. No 2R target: breakeven at 1R, trail
# from TRAIL_START_R. Same books and limits as the minute-12 check. Logged as "OPEN 5m".
BREAKOUT_OPEN_CHECK = time(9, 19, 30)
OPEN_BO_MIN_STOP_PCT = 0.003
# 1-MINUTE OPENING ENTRY (15 Dec 2026), replaces the 09:19:30 check above (OPEN_MODE "1m"; "5m" = the old check):
# at OPEN_1M_CHECK (09:15:50) the same scan (universe, 1H range rule, move band vs the 09:15 open, ranking, margin /
# lot checks) on the FIRST 1-MINUTE candle (09:15:00-09:16:00) as it stands: one batched quote call gives every
# symbol's LTP and day open / high / low (= the first minute's OHL); no per-symbol history calls (a symbol whose quote
# lacks the OHLC is skipped). The rank-1 candidate per book is entered at once (target: order before 09:16:00, the
# entry time is logged). Stop = the other end of the first 1m candle (low for longs, high for shorts) -/+ 1 tick,
# capped at OPEN_1M_MAX_STOP_PCT from the entry; tighter than OPEN_1M_MIN_STOP_PCT -> widened to it (no
# OPEN_BO_MIN_STOP_PCT). After entry exactly as the opening entries (BE 1R, trail, 15:15, no target). Standby list until
# OPEN_BO_STANDBY_UNTIL with these levels. Logged "OPEN 1M" / "OPEN 1M STANDBY".
# UNTESTED: we only have 5m history (no 1m backtest) - review after 2 weeks (29 Dec 2026).
OPEN_MODE = os.getenv("OPEN_MODE", "1m").strip().lower()
OPEN_1M_CHECK = time(9, 15, 50)
OPEN_1M_END = time(9, 16, 0)          # end of the first 1m candle: entries are tried until then, then the standby list
OPEN_1M_MAX_STOP_PCT = 0.005
OPEN_1M_MIN_STOP_PCT = 0.0015
PREOPEN_REFRESH_FROM = time(8, 50)    # a bot started overnight builds its 1H ranges / margins before the open
MARGIN_PREFETCH_BY_1M = time(9, 15, 30)
# Move band (25 Nov): at the 09:19:30 check only breaks whose first 5m move (LTP vs the 09:15 open, in the breakout
# direction) is between these qualify; the rest are skipped and logged in candidates.csv as "outside move band".
# Among those that qualify the biggest move is taken first (before 25 Nov: the furthest beyond the range first).
OPEN_BO_MIN_MOVE_PCT = 0.003     # 0.3% since 2 Dec 2026 (25 Nov - 1 Dec: 1%)
OPEN_BO_MAX_MOVE_PCT = 0.02
# Ranking (2 Dec 2026), per book, of the 09:19:30 candidates in the move band (replaces "biggest move first"):
#   0) skip a candidate whose 1 lot needs more margin than the book's balance. The 1-lot margin is prefetched for every
#      1H range after the evening refresh (or before 09:19:15 if missing) and scaled by LTP / the price at prefetch;
#      try_enter still checks the exact margin. Logged "1 lot needs ₹X > balance".
#   1) liquidity: split into the more liquid half and the less liquid half by today's traded value so far (quote
#      volume x LTP; one quote call, the top-5 depth would need one call per symbol and could not finish before 09:20).
#      Odd count: the middle one goes to the more liquid half. The more liquid half ranks first.
#   2) within each half: the tightest 1H range first (body high - body low) / body low.
#   3) tie-break: the tightest stop first (stop distance % from the LTP, after the 0.3% minimum).
# Top candidate is taken; if its entry fails the next is tried. The untried ones go on the standby list until
# OPEN_BO_STANDBY_UNTIL: when the book becomes free (any exit), the next one in rank order is entered ("OPEN 5m STANDBY")
# only if its stop level (first 5m candle low / high as of 09:19:30) has not been traded since, its move from the 09:15
# open is still in the band with the LTP beyond the range edge, the LTP is no more than OPEN_BO_STANDBY_MAX_MOVE_PCT
# beyond its 09:19:30 LTP, and 1 lot fits the margin; otherwise STANDBY_DROP with the reason and the next is tried.
OPEN_BO_STANDBY_UNTIL = time(9, 45)
OPEN_BO_STANDBY_MAX_MOVE_PCT = 0.005
MARGIN_PREFETCH_MAX_AGE_H = 96      # an older 1-lot margin prefetch is fetched again in the morning (weekend = ok)
# Minute-12 15m check (1H BREAKOUT / 1H BREAKDOWN, 2 Dec 2026): stop = the closest to entry of the range stop, this
# share of the entry, or the 10%-of-account cap (stop_basis "2% cap"). Not applied to the 09:19:30 OPEN 5m entries.
BREAKOUT_MAX_STOP_PCT = 0.02
# Entry execution (25 Nov 2026, all books; execution.py): capped IOC limit orders on the future instead of a market
# order (paper: simulated on the live 5-level depth instead of filling at the LTP). Reference = best ask (long) /
# best bid (short) at the signal; cap = reference +/- ENTRY_SLIP_CAP_PCT; children of at most what rests at the best
# level, 1 tick worse each, ~1 s apart; one retry with a fresh book; keep what filled, nothing = skipped.
# Size capped at LIQ_CAP_PCT_OF_DEPTH of the top-5 quantity on our side; under 1 lot = "too little liquidity".
# Exits are market orders (paper: their slippage is estimated on the live depth and logged, P&L unchanged), except:
ENTRY_SLIP_CAP_PCT = 0.001
LIQ_CAP_PCT_OF_DEPTH = 0.20
ENTRY_MAX_CHILDREN = 20       # safety limit per attempt (each child = one depth call + ~1 s)
# Limit exits (26 Nov 2026, paper mode; execution.py). A TRAIL STOP whose market sell (buy for a short) would slip more
# than EXIT_SLIP_CAP_PCT on the live depth exits with limit orders: children from the best bid, 1 tick worse each,
# never below the trail stop - EXIT_SLIP_CAP_PCT (the floor); the rest waits at the floor, checked every 3 s, until it
# fills or the price comes back to entry + EXIT_GUARD_R x R: then the rest goes at market. Breakeven stops, first
# stops and targets: market, as before. At SQUARE_OFF_LIMIT (15:10) every open position starts a limit exit the same
# way (reference = best bid / ask then; its stop still sends the rest to market); what is left at 15:15 goes at market.
# Live mode: exits stay market orders (not wired yet).
EXIT_SLIP_CAP_PCT = 0.001
EXIT_GUARD_R = 0.5
EXIT_MAX_CHILDREN = 20
IMBALANCE_MIN_SHARE = 0.55  # order book: longs need bids >= 55% of total book qty, shorts need asks >= 55%
# The filter was never backtested (no historical order books) and blocked nearly every signal, so it is OFF:
# the bid/ask share is still looked up and written into each signal/entry log for later analysis.
IMBALANCE_FILTER = False
RISK_REWARD = 2.0       # take-profit = 2 x stop distance (intraday only, so 1:2)
MAX_LOSS_PCT = 0.10     # stop never further than a loss of 10% of the whole account balance (measured on spot)
BACKUP_LOSS_PCT = 0.12  # live only: backup SL-M on the future at a 12% loss, in case the bot can't act
BREAKEVEN_AT_R = 1.0    # once price reaches 1:1, move the stop to entry
# Trend-day trail (all 3 strategies): if at entry today's open is within OPEN_EXTREME_TOL of the day's high (shorts)
# or the day's low (longs), the trade has NO fixed target. Breakeven at 1R still applies; from TRAIL_START_R the stop
# trails in whole-R steps TRAIL_GAP_R behind (3R -> stop at 2R, 4R -> 3R ...); exit on that stop or the 15:15 square-off.
OPEN_EXTREME_TOL = 0.001
TRAIL_START_R = 3
TRAIL_GAP_R = 1
MAX_LOTS = int(os.getenv("MAX_LOTS", "0"))   # 0 = no cap: buy as many lots as the balance's margin allows
DAILY_LOSS_LIMIT_PCT = 0.50   # stop new entries after losing 50% of the day's opening balance

# ---------- Session (IST) ----------
MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)
ENTRY_CUTOFF = time(15, 0)     # no new entries after this
ENTRY_START = time(9, 30)      # skip the opening 15 minutes: no entries before this, and setup candles
                               # (short A, long C1) must start at or after it
SQUARE_OFF_LIMIT = time(15, 10)  # paper: start limit exits on every open position (see EXIT_SLIP_CAP_PCT)
SQUARE_OFF = time(15, 15)      # close everything, profit or loss
LOGIN_PROMPT_TIME = time(8, 45)

# ---------- Paper-mode charges (15 Dec 2026: replace the flat COST_PER_ROUND_TRIP of Rs 150) ----------
# Fyers stock futures, per trade, on the actual fill prices x qty of both legs (trader.charges). Turnover = entry
# value + exit value; the buy leg is the entry for a long and the exit for a short.
BROKERAGE_PER_ORDER = 20.0      # Rs 20 per executed order: entry + exit = 2 orders per trade
STT_SELL_PCT = 0.0005           # STT 0.05% of the SELL-side turnover (futures, Budget 2026 rate)
EXCH_TXN_PCT = 0.0000173        # NSE exchange transaction charge 0.00173% of turnover (both sides)
SEBI_PER_CRORE = 10.0           # SEBI turnover fee Rs 10 per crore (1e7) of turnover (both sides)
STAMP_BUY_PCT = 0.00002         # stamp duty 0.002% of the BUY-side turnover
GST_PCT = 0.18                  # GST 18% on (brokerage + exchange charge + SEBI fee)
ORDERS_PER_TRADE = 2            # entry + exit (the IOC children of one entry count as one order here)
COST_PER_ROUND_TRIP = float(os.getenv("COST_PER_ROUND_TRIP", "150"))   # old flat charge: only for restating history

# ---------- Equity intraday charges (15 Dec 2026): the NSE alerts' would-be trades on spot (trader.equity_charges) --
EQ_BROKERAGE_PER_ORDER = 20.0   # Rs 20 per executed order, entry + exit
EQ_STT_SELL_PCT = 0.00025       # STT 0.025% of the sell side (intraday equity)
EQ_EXCH_TXN_PCT = 0.0000297     # NSE transaction charge 0.00297% of turnover
EQ_SEBI_PER_CRORE = 10.0        # SEBI Rs 10 per crore of turnover
EQ_STAMP_BUY_PCT = 0.00003      # stamp duty 0.003% of the buy side
EQ_GST_PCT = 0.18               # GST 18% on brokerage + transaction charge + SEBI fee

# ---------- Paper books: opening entries only (15 Dec 2026) ----------
# 1H BREAKOUT / 1H BREAKDOWN paper-trade ONLY the opening entries: the 09:15:50 OPEN 1M entry and its standby list
# until OPEN_BO_STANDBY_UNTIL (09:45). After that no new automatic entries (the minute-12 1H setups are alerts only);
# open trades are managed as always (stops, breakeven, trail, 15:15). The futures 1H ranges are then only built
# before the open and after the close (for the next morning), not every hour.
BO_OPENING_ONLY = True

# ---------- NSE alerts on SPOT prices (15 Dec 2026; spot_alerts.py) ----------
# The four strategies' alert signals are computed on the stocks' cash listings (NSE:<SYMBOL>-EQ) of the F&O universe:
# hourly 1H candles (ranges + 2H RSI arms), 5m / 15m candles of the armed stocks (divergence), batched quotes for the
# minute-12 breakout check (the 15m candle's open = a quote snapshot at the candle's start). Entry / stop / target in
# spot prices. Size: shares so the loss at the stop = SPOT_ALERT_RISK, at most SPOT_ALERT_MAX_VALUE of position value.
ALERTS_ON_SPOT = True
SPOT_ALERT_RISK = 2500.0        # 1% of Rs 2.5L
SPOT_ALERT_MAX_VALUE = 1250000.0   # 5x intraday leverage on Rs 2.5L

# ---------- NIFTY STRADDLE paper book (15 Dec 2026; straddle.py) ----------
# Backtest trading-lab/scripts/nifty_options_combined.py (Dec 2025 - Dec 2026, 1 lot): +Rs 517/trade, 74% win,
# ~3 trades/week, max DD -9.5%. Own Rs 3L book (data/straddle_state.json), one straddle at a time, flat by 15:15.
STRADDLE_ENABLED = _bool("STRADDLE_ENABLED", True)
STRADDLE_CAPITAL = 300000.0
STRADDLE_INDEX = "NSE:NIFTY50-INDEX"
STRADDLE_UNDERLYING = "NIFTY"            # symbol master column 13
STRADDLE_STEP = 50                       # ATM = index price rounded to the nearest 50
# Rule A: 0 or 1 trading days to the weekly expiry: sell the ATM CE + PE at 09:20 (strike from the 09:15-09:20 5m
# close), each leg's stop +50% of its fill. Rule B (other days): first completed 5m candle ending 10:00-13:30 with
# |close - 09:15 open| >= 0.5% of the open and the last 12 candles' high-low <= 0.25% of the close -> ATM straddle at
# that close, leg stops +30%. Max one straddle a day; whatever is open closes at 15:15.
STRADDLE_A_MAX_DTE = 1
STRADDLE_A_TIME = time(9, 20)
STRADDLE_A_LATEST = time(9, 23)          # a bot that reaches 09:20 later than this skips Rule A (logged)
STRADDLE_A_STOP = 0.50
STRADDLE_B_FROM, STRADDLE_B_TO = time(10, 0), time(13, 30)
STRADDLE_B_MOVE = 0.005
STRADDLE_B_RANGE = 0.0025
STRADDLE_B_CANDLES = 12
STRADDLE_B_STOP = 0.30
STRADDLE_CLOSE = time(15, 15)
STRADDLE_CHECK_S = 3                     # leg stops on the option LTP every 3 s
STRADDLE_NO_PRICE_ALERT_S = 60
STRADDLE_MAX_DD = 0.20                   # book equity 20% below its start -> close all, pause (/straddleresume)
STRADDLE_WIDE_SPREAD = 0.02              # spread > 2% of the premium: trade, but flag it
# options charges (2026): brokerage Rs 20 per executed order, STT 0.15% of the SELL premium turnover, NSE transaction
# 0.03503% of premium turnover (both sides), SEBI Rs 10 / crore, stamp duty 0.003% of the BUY side, GST 18% on
# brokerage + transaction + SEBI
OPT_BROKERAGE_PER_ORDER = 20.0
OPT_STT_SELL_PCT = 0.0015
OPT_EXCH_TXN_PCT = 0.0003503
OPT_SEBI_PER_CRORE = 10.0
OPT_STAMP_BUY_PCT = 0.00003
OPT_GST_PCT = 0.18
# NSE trading holidays (weekdays without trading). 2025-2026: the weekdays missing from the NIFTY index candles in
# trading-lab/data_nse (exact), + 25 Dec 2026. 2027: ADD the NSE list when it is published (until then only the
# weekend is known; the symbol master's expiry dates already account for holidays).
NSE_HOLIDAYS = frozenset([
    "2025-02-26", "2025-03-14", "2025-03-31", "2025-04-10", "2025-04-14", "2025-04-18", "2025-05-01", "2025-08-15",
    "2025-08-27", "2025-10-02", "2025-10-22", "2025-11-05", "2025-12-25", "2026-01-15", "2026-01-26", "2026-03-03",
    "2026-03-26", "2026-03-31", "2026-04-03", "2026-04-14", "2026-05-01", "2026-05-28", "2026-06-26", "2026-09-14",
    "2026-10-02", "2026-10-20", "2026-11-10", "2026-11-24", "2026-12-25"])

# ---------- Retired paper books (15 Dec 2026) ----------
# No new paper trades in these books; they keep their balance and history (website: retired section) and keep
# scanning: their signals still go out as manual-trading alerts (ALERTS_*).
RETIRED_BOOKS = ("2H RSI LONG", "2H RSI SHORT")

# ---------- Manual-trading alerts (15 Dec 2026; alerts.py) ----------
# Every valid normal signal of 1H BREAKOUT / 1H BREAKDOWN (minute-12 check, not the 09:15:50 OPEN 1M entry) and of
# 2H RSI LONG / 2H RSI SHORT, whether or not the paper book is free or retired. Telegram (grouped per minute, at
# most ALERTS_TG_MAX listed) + data/alerts.csv (website "Alerts", synced to trading-lab) + data/alerts_status.json.
ALERTS_ENABLED = True
ALERT_CAPITAL = 250000.0        # suggested manual size: lots for Rs 2.5L at the book's sizing (margin lots)
ALERT_VALID_MIN = 15            # valid for 15 min ...
ALERT_VALID_MOVE_PCT = 0.003    # ... or until the price is 0.3% beyond the entry in the trade direction
ALERTS_TG_MAX = 8
ALERTS_SETTINGS = Path.home() / ".bot_alerts.json"   # {"nse": true, "crypto": true}: /alerts on|off (both bots)

# ---------- Plumbing ----------
API_CALLS_PER_SEC = 2.5
POSITION_POLL_SECONDS = 3
ORDER_TAG = "JYBOT"
DATA_DIR = Path(__file__).parent / "data"
DATA_DIR.mkdir(exist_ok=True)

# 16 Dec 2026: alert confidence score (confidence.py) - market direction band = this index vs the day's open
CONF_DIRECTION_INDEX = "NSE:NIFTY50-INDEX"

# ---------- Four NSE paper books (16 Dec 2026; nsebooks.py) ----------
# Own Rs 2.5L each (data/nsebooks_state.json), paper fills on the live depth, honest charges (futures: the rates
# above; SNAP-BACK cash MIS: EQ_*). Every signal also goes to the alerts. Rules: nsebooks.py docstring.
NSEBOOKS_ENABLED = _bool("NSEBOOKS_ENABLED", True)
NB_CAPITAL = 250000.0
NB_CLOSE = time(15, 15)          # intraday books close here; the flag books close here on the next trading day
NB_CHECK_S = 3                   # stops / time exits on the LTP every 3 s
# BIG GAP SHORT (backtest scripts/stock_gapdown_short.py: 33 trades in 2 yrs, +4.9%/trade, 76% win, worst -2.1%)
GAP_TIME = time(9, 20)
GAP_LATEST = time(9, 25)         # a bot that reaches 09:20 later than this skips the day (logged)
GAP_REL = -0.08                  # relative gap (vs the median F&O stock future) at or below -8%
GAP_MAX = 2                      # at most 2 a day, the balance split equally
GAP_STOP = 0.02                  # +2% above the fill
# SNAP-BACK 3% (scripts/stock_snapback_spot.py / stock_snapback_account.py: ~1.2 trades/day, +0.09%/trade net)
SNAP_SNAPSHOT_FROM = time(9, 25) # LTP snapshots of every F&O stock's cash listing at each 5m close from here...
SNAP_ENTRY_TO = time(14, 15)     # ...to the last entry (the 14:10 signal enters at the 14:15 close)
SNAP_FROM, SNAP_TO = time(9, 40), time(14, 10)
SNAP_REL = 0.03                  # |15-min return - median| >= 3%
SNAP_MIN_STOCKS = 100            # no check with fewer prices than this (the backtest's minimum)
SNAP_MAX_OPEN = 2
SNAP_STOP = 0.01
SNAP_HOLD_MIN = 60
# 18 Dec 2026: 15m candle trail on the stock's cash listing (09:15 grid; only candles that start after the entry). At each
# close: LONG + green candle -> stop = max(stop, its low); SHORT + red -> stop = min(stop, its high). Never loosens.
SNAP_TRAIL = True
SNAP_TRAIL_DELAY_S = 3           # read the candle this long after it closes (Fyers history)...
SNAP_TRAIL_RETRY_S = 5           # ...retry this often while it is missing...
SNAP_TRAIL_GIVEUP_S = 60         # ...and after this long past the close keep the stop and log it
SNAP_LEVERAGE = 2.5              # 16 Dec 2026: position value = 2.5x the book balance (was 1x)...
SNAP_MAX_EXPOSURE = 5.0          # ...2 open at most, so all open SNAP-BACK positions together never exceed 5x (MIS 5x)
SNAP_MIS_MARGIN = 0.20           # fallback only: MIS margin as a share of the value when the Fyers margin lookup fails
# BULL / BEAR FLAG MIDLINE (15m channel rule, flagchannel.py; trading-lab scripts/stock_flag_channel.py)
# pole / channel / touch rules live in flagchannel.py (15m channel rule since 16 Dec 2026)
FLAG_MAX_STOP, FLAG_MIN_STOP = 0.02, 0.0015
FLAG_MAX_OPEN = 3
FLAG_LAST_ENTRY = time(15, 0)
FLAG_REFRESH_AT = (time(10, 15), time(11, 15), time(12, 15), time(13, 15), time(14, 15), time(15, 15), time(15, 30))
FLAG_CHUNK = 8                   # futures per loop in the hourly refresh (about 3 s; the bot keeps running between)
FLAG_CHECK_SECOND = 3            # the 14th-minute check runs 3 s into that minute

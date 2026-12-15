#!/usr/bin/env python3
"""Restate the paper charges of every trade since books_since with the honest per-trade charges (15 Dec 2026).

    venv/bin/python tools/restate_charges.py [DATA_DIR]            # dry run: before/after table per book, no writes
    venv/bin/python tools/restate_charges.py [DATA_DIR] --apply    # rewrite trades.csv + state.json (bot STOPPED)

For each PAPER trade with exit_time >= state.books_since: charges = trader.charges(side, fut_entry, fut_exit, qty);
costs = total_charges, net_pnl = gross_pnl - costs; each book's running balance is rebuilt from STARTING_CAPITAL in
exit order. The old costs / net_pnl / balance are kept in costs_old / net_pnl_old / balance_old (nothing is lost).
state.json: every book's balance = the rebuilt balance, day_start_balance = it minus today's restated net P&L;
positions are not touched. Backups: trades.csv.bak-restate-<time>, state.json.bak-restate-<time>.
Trades before books_since and LIVE rows are left as they are. Running it twice changes nothing (the *_old columns of
an already restated row are kept)."""
import csv
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402
import trader  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def restate(data_dir, today=None):
    """-> (rows, header, table, state); rows/state restated in memory."""
    st = json.loads((data_dir / "state.json").read_text())
    since = st.get("books_since", "")
    today = today or datetime.now(IST).date().isoformat()
    with (data_dir / "trades.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    bal = {b: config.STARTING_CAPITAL for b in trader.BOOKS}
    table = {b: {"trades": 0, "old_charges": 0.0, "new_charges": 0.0, "old_balance": st["books"][b]["balance"],
                 "today_net": 0.0, "old_sum": 0.0} for b in trader.BOOKS}
    order = sorted((i for i, r in enumerate(rows) if r.get("mode") == "PAPER" and r.get("exit_time", "") >= since
                    and r.get("strategy") in bal), key=lambda i: rows[i]["exit_time"])
    for i in order:
        r, b = rows[i], rows[i]["strategy"]
        first = r.get("costs_old") in (None, "")          # not restated before: the current values are the old ones
        if first:
            r["costs_old"], r["net_pnl_old"], r["balance_old"] = r["costs"], r["net_pnl"], r["balance"]
        side, qty = r["side"], f(r["qty"])
        ch = trader.charges(side, f(r["fut_entry"]), f(r["fut_exit"]), qty)
        gross = f(r["gross_pnl"])
        old_cost = f(r["costs_old"]) or 0.0
        net = round(gross - ch["total_charges"], 2)
        bal[b] = round(bal[b] + net, 2)
        r.update({k: ch[k] for k in trader.CHARGE_COLS})
        r["costs"], r["net_pnl"], r["balance"] = ch["total_charges"], net, bal[b]
        t = table[b]
        t["trades"] += 1
        t["old_charges"] += old_cost
        t["new_charges"] += ch["total_charges"]
        t["old_sum"] += f(r["net_pnl_old"]) or 0.0
        if r["exit_time"][:10] >= today:
            t["today_net"] += net
    for b, t in table.items():
        t["new_balance"] = bal[b]
        t["check_old"] = round(config.STARTING_CAPITAL + t["old_sum"], 2)   # old balance rebuilt from the old net P&L
        bk = st["books"][b]
        delta = round(bal[b] - bk["balance"], 2)
        t["delta"] = delta
        bk["balance"] = bal[b]
        bk["day_start_balance"] = round(bal[b] - t["today_net"], 2)      # = the new balance before today's trades
    return rows, trader.TRADE_COLS, table, st


def print_table(table):
    print(f"{'book':14} {'trades':>6} {'old charges':>12} {'new charges':>12} {'old balance':>13} {'new balance':>13} "
          f"{'change':>10}")
    tot = [0, 0.0, 0.0, 0.0, 0.0]
    for b, t in table.items():
        print(f"{b:14} {t['trades']:>6} {t['old_charges']:>12,.2f} {t['new_charges']:>12,.2f} {t['old_balance']:>13,.2f} "
              f"{t['new_balance']:>13,.2f} {t['new_balance'] - t['old_balance']:>+10,.2f}"
              + ("" if abs(t["check_old"] - t["old_balance"]) < 0.02 else
                 f"   (note: old balance rebuilt from trades.csv = {t['check_old']:,.2f})"))
        for k, v in zip(range(5), (t["trades"], t["old_charges"], t["new_charges"], t["old_balance"], t["new_balance"])):
            tot[k] += v
    print(f"{'ALL':14} {tot[0]:>6} {tot[1]:>12,.2f} {tot[2]:>12,.2f} {tot[3]:>13,.2f} {tot[4]:>13,.2f} "
          f"{tot[4] - tot[3]:>+10,.2f}")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    data_dir = Path(args[0]) if args else config.DATA_DIR
    apply = "--apply" in sys.argv
    if apply and data_dir.resolve() == (Path.home() / "fyers_bot" / "data").resolve():
        act = subprocess.run(["systemctl", "is-active", "fyers-bot"], capture_output=True, text=True).stdout.strip()
        if act == "active":
            raise SystemExit("fyers-bot is running: stop it first (state.json would be overwritten by the bot).")
    rows, cols, table, st = restate(data_dir)
    print_table(table)
    if not apply:
        print("\ndry run: nothing written (--apply to write)")
        return
    stamp = datetime.now(IST).strftime("%Y%m%d-%H%M%S")
    for name in ("trades.csv", "state.json"):
        src = data_dir / name
        (data_dir / f"{name}.bak-restate-{stamp}").write_bytes(src.read_bytes())
    tmp = data_dir / "trades.csv.tmp"
    with tmp.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, data_dir / "trades.csv")
    tmp = data_dir / "state.json.tmp"
    tmp.write_text(json.dumps(st, indent=2, default=str))
    os.replace(tmp, data_dir / "state.json")
    print(f"\nwritten: trades.csv and state.json (backups *.bak-restate-{stamp})")


if __name__ == "__main__":
    main()

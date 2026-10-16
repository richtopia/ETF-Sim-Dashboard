"""
Parameter sweep for the SPY 0DTE Momentum strategy.

Replays the same simulation as backtest_0dte.py over a grid of strategy
variants (entry time, VWAP band, momentum threshold, time-stop, trend
filter) and reports stats per variant, including a train/test split so
improvements are validated out-of-sample:

    train = first half of the sample (used to pick the best variant)
    test  = second half (must also be positive to trust the variant)

Usage:
    python live/optimize_0dte.py [--days 120]

Option prices are Black-Scholes synthetics (no bid/ask, no gamma); results
are directional evidence for parameter choice, not a guarantee of live P&L.
"""

import argparse
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "live"))

import pandas as pd  # noqa: E402

import alpaca_0dte as a0  # noqa: E402
from backtest_0dte import (  # noqa: E402
    BUDGET, load_alpaca_daily, load_alpaca_intraday,
)

BASE = {
    "name": "BASE (current live params)",
    "entry_at": "10:00",       # signal + entry time ET
    "band": 0.0005,            # VWAP band
    "mom_min": 0.0,            # min 10-min momentum
    "tp": 0.99,                # take profit
    "sl": -0.50,               # stop loss
    "time_stop": "15:40",      # hard close
    "trend_filter": False,     # trade only in direction of 20d SMA
    "vwap_exit": False,        # exit when price crosses back through VWAP
}

VARIANTS = [
    BASE,
    dict(BASE, name="entry 10:30", entry_at="10:30"),
    dict(BASE, name="entry 11:00", entry_at="11:00"),
    dict(BASE, name="band 0.10%", band=0.001),
    dict(BASE, name="band 0.20%", band=0.002),
    dict(BASE, name="mom >= 0.05%", mom_min=0.0005),
    dict(BASE, name="mom >= 0.10%", mom_min=0.001),
    dict(BASE, name="time stop 12:00", time_stop="12:00"),
    dict(BASE, name="time stop 13:00", time_stop="13:00"),
    dict(BASE, name="time stop 14:00", time_stop="14:00"),
    dict(BASE, name="trend filter (20d SMA)", trend_filter=True),
    dict(BASE, name="VWAP exit", vwap_exit=True),
    dict(BASE, name="combo A: 10:30+band.1%+stop13:00+trend",
         entry_at="10:30", band=0.001, time_stop="13:00",
         trend_filter=True),
    dict(BASE, name="combo B: 10:00+band.1%+stop12:00+trend",
         band=0.001, time_stop="12:00", trend_filter=True),
    dict(BASE, name="combo C: 10:30+band.1%+stop12:00+trend+vwap",
         entry_at="10:30", band=0.001, time_stop="12:00",
         trend_filter=True, vwap_exit=True),
]


def signal(bars, band, mom_min, mom_win=10):
    if bars is None or len(bars) < 15:
        return None, None, None, None
    volume = bars["volume"].fillna(0)
    typical = (bars["high"] + bars["low"] + bars["close"]) / 3.0
    vwap = (typical * volume).sum() / volume.sum() if volume.sum() else None
    if vwap is None or vwap <= 0:
        return None, None, None, None
    price = float(bars["close"].iloc[-1])
    anchor = bars["close"].iloc[-(mom_win + 1)]
    mom = (price - anchor) / anchor if anchor else 0.0
    bull = price > vwap * (1.0 + band) and mom >= mom_min
    bear = price < vwap * (1.0 - band) and mom <= -mom_min
    if bull:
        return "call", price, vwap, mom
    if bear:
        return "put", price, vwap, mom
    return None, price, vwap, mom


def simulate_day(bars_day, prior_closes, params):
    """Simulate one day with the given params. Returns trade dict or None."""
    entry_at = params["entry_at"]
    entry_bars = bars_day.between_time("09:30", entry_at)
    side, price, vwap, mom = signal(entry_bars, params["band"],
                                    params["mom_min"])
    if side is None or price is None:
        return None
    if params["trend_filter"] and prior_closes is not None \
            and len(prior_closes) >= 20:
        sma20 = float(prior_closes.tail(20).mean())
        if price > sma20 and side == "put":
            return None
        if price < sma20 and side == "call":
            return None

    strike = float(round(price))
    symbol = a0.option_symbol("SPY", bars_day.index[0].date(), side, strike)
    day0 = bars_day.index[0].normalize()
    t0 = day0.replace(hour=int(entry_at[:2]), minute=int(entry_at[3:]))
    hard = day0.replace(hour=int(params["time_stop"][:2]),
                        minute=int(params["time_stop"][3:]))
    vol = a0.realized_vol_annual(prior_closes) \
        if prior_closes is not None and len(prior_closes) >= 10 else 0.20

    def prem_at(ts, S):
        T = a0.time_to_close_years(ts, ts.replace(hour=16, minute=0))
        return a0.bs_premium(side, S, strike, T, sigma=vol)

    entry_prem = prem_at(t0, price)
    if entry_prem <= 0:
        return None
    qty = max(1, int(BUDGET / (entry_prem * 100.0)))

    marks = bars_day[(bars_day.index >= t0) & (bars_day.index < hard)]
    marks = marks.iloc[::5]
    exit_reason, exit_prem, exit_time, pnl_pct = "time_stop", entry_prem, None, 0.0
    for ts, row in marks.iterrows():
        prem = prem_at(ts, float(row["close"]))
        pnl_pct = (prem - entry_prem) / entry_prem
        if pnl_pct <= params["sl"]:
            exit_reason, exit_prem, exit_time = "stop_loss", prem, ts
            break
        if pnl_pct >= params["tp"]:
            exit_reason, exit_prem, exit_time = "take_profit", prem, ts
            break
        if params["vwap_exit"] and vwap:
            if side == "call" and row["close"] < vwap:
                exit_reason, exit_prem, exit_time = "vwap_exit", prem, ts
                break
            if side == "put" and row["close"] > vwap:
                exit_reason, exit_prem, exit_time = "vwap_exit", prem, ts
                break
    if exit_reason == "time_stop" and len(marks):
        exit_prem = prem_at(marks.index[-1], float(marks["close"].iloc[-1]))
        pnl_pct = (exit_prem - entry_prem) / entry_prem

    return {"date": bars_day.index[0].date(), "side": side,
            "symbol": symbol, "entry": price, "premium": entry_prem,
            "qty": qty, "exit": exit_reason, "pnl_pct": pnl_pct,
            "pnl": (exit_prem - entry_prem) * qty}


def stats(trades):
    if not trades:
        return dict(n=0, win=0.0, pnl=0.0, pf=0.0, dd=0.0)
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gross_w = sum(t["pnl"] for t in wins)
    gross_l = abs(sum(t["pnl"] for t in losses))
    equity, peak, max_dd = 0.0, 0.0, 0.0
    for t in trades:
        equity += t["pnl"]
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return dict(n=len(trades), win=100.0 * len(wins) / len(trades),
                pnl=sum(t["pnl"] for t in trades),
                pf=gross_w / gross_l if gross_l else 0.0, dd=max_dd)


def main():
    parser = argparse.ArgumentParser(description="0DTE parameter sweep")
    parser.add_argument("--days", type=int, default=120)
    args = parser.parse_args()

    print("fetching %d calendar days of SPY 1-min bars (Alpaca IEX)..." % args.days)
    intraday = load_alpaca_intraday(args.days)
    if intraday is None or intraday.empty:
        print("ERROR: no intraday data")
        sys.exit(1)
    daily = load_alpaca_daily()

    days_sorted = sorted(set(intraday.index.date))
    mid = days_sorted[len(days_sorted) // 2]
    print("sample: %s -> %s (%d days) | train <= %s | test > %s"
          % (days_sorted[0], days_sorted[-1], len(days_sorted), mid, mid))

    rows = []
    for params in VARIANTS:
        trades = []
        for day, bars_day in intraday.groupby(intraday.index.date):
            prior = None
            if daily is not None:
                prior = daily[daily.index < pd.Timestamp(day).normalize()]
            trade = simulate_day(bars_day, prior, params)
            if trade:
                trades.append(trade)
        s = stats(trades)
        train = stats([t for t in trades if t["date"] <= mid])
        test = stats([t for t in trades if t["date"] > mid])
        rows.append((params["name"], s, train, test,
                     sum(1 for t in trades if t["exit"] == "take_profit"),
                     sum(1 for t in trades if t["exit"] == "stop_loss"),
                     sum(1 for t in trades if t["exit"] == "time_stop")))

    print("-" * 140)
    print("%-36s %5s %6s %9s %6s %8s | %10s %8s | %10s %8s | %s %s %s"
          % ("variant", "n", "win%", "P&L $", "PF", "maxDD $",
             "train $", "n", "test $", "n", "TP", "SL", "TS"))
    print("-" * 140)
    for name, s, train, test, tp, sl, ts in rows:
        print("%-36s %5d %5.0f%% %+9.0f %6.2f %8.0f | %+10.0f %8d | %+10.0f %8d | %3d %3d %3d"
              % (name, s["n"], s["win"], s["pnl"], s["pf"], s["dd"],
                 train["pnl"], train["n"], test["pnl"], test["n"], tp, sl, ts))
    print("-" * 140)


if __name__ == "__main__":
    main()

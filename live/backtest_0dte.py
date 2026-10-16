"""
Sanity backtest for the SPY 0DTE Momentum strategy using recent intraday
SPY bars (yfinance 1-minute, last ~7 calendar days).

For each trading day it replays the exact live logic:
    signal   = VWAP(09:30-10:00) + 10-min momentum at 10:00 ET
    entry    = ATM 0DTE call/put, premium from Black-Scholes, $50k budget
    manage   = 5-min marks: +100% take profit / -50% stop loss /
               hard close 20 min before the session close
    P&L      = (exit_premium - entry_premium) * contracts

Usage:
    python live/backtest_0dte.py [--days 7]

NOTE: this is a rough sanity check of signal/exit logic with synthetic
(Black-Scholes) option prices, not a substitute for a full options
backtest. Daily option premium estimates assume a constant 20-day
realized vol and ignore bid/ask, fees and gamma effects.
"""

import argparse
import math
import sys
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "live"))

import pandas as pd  # noqa: E402

import alpaca_0dte as a0  # noqa: E402  (bs_premium, option_symbol, VWAP signal)

BUDGET = 50_000.0     # 50% of a $100k account per day
ENTRY_T = dtime(10, 0)


def load_intraday(days):
    import yfinance as yf
    data = yf.download("SPY", interval="1m", period="%dd" % (days + 1),
                       progress=False, auto_adjust=True, threads=False)
    if data is None or data.empty:
        return None
    if isinstance(data.columns, pd.MultiIndex):
        data.columns = data.columns.droplevel(
            data.columns.names.index("Ticker"))
    df = data.reset_index()
    df.columns = [str(c).lower() for c in df.columns]
    ts_col = "datetime" if "datetime" in df.columns else df.columns[0]
    df["ts"] = pd.to_datetime(df[ts_col]).dt.tz_localize(None)
    df["ts"] = (df["ts"].dt.tz_localize("UTC")
                .dt.tz_convert(a0.ny_tz()).dt.tz_localize(None))
    df = df.set_index("ts").sort_index()
    return df[["open", "high", "low", "close", "volume"]]


def load_daily_vol():
    import yfinance as yf
    data = yf.download("SPY", interval="1d", period="6mo", progress=False,
                       auto_adjust=True, threads=False)
    if data is None or data.empty:
        return 0.20
    if isinstance(data.columns, pd.MultiIndex):
        data.columns = data.columns.droplevel(
            data.columns.names.index("Ticker"))
    return a0.realized_vol_annual(data["Close"])


def simulate_day(bars_day, vol, prior_closes=None):
    """Simulate one trading day with the LIVE (tuned) strategy parameters.
    bars_day: 1-min SPY bars for that day. prior_closes: daily SPY closes
    strictly before this day (for the 20d SMA trend filter)."""
    params = a0.strategy_params()
    entry_bars = bars_day.between_time("09:30", "10:00")
    if len(entry_bars) < 15:
        return None

    side, price, vwap, mom = a0.compute_signal(
        entry_bars, band=params["band"], mom_min=params["mom_min"])
    if side is None:
        return {"signal": "none", "date": bars_day.index[0].date()}
    if params["trend_filter"] and prior_closes is not None \
            and len(prior_closes) >= 20:
        sma20 = float(pd.Series(prior_closes).tail(20).mean())
        if (side == "call" and price < sma20) or \
                (side == "put" and price > sma20):
            return {"signal": "trend_filtered", "date":
                    bars_day.index[0].date()}

    strike = float(round(price))
    expiry = bars_day.index[0].date()
    symbol = a0.option_symbol("SPY", expiry, side, strike)

    def prem_at(ts, S):
        T = a0.time_to_close_years(ts, ts.replace(hour=16, minute=0))
        return a0.bs_premium(side, S, strike, T, sigma=vol)

    t0 = bars_day.index[0].normalize().replace(hour=10, minute=0)
    entry_prem = prem_at(t0, price)
    if entry_prem <= 0:
        return {"signal": "error", "date": bars_day.index[0].date()}

    qty = max(1, int(BUDGET / (entry_prem * 100.0)))

    # replay in 5-min steps until the configured time stop (12:00 ET tuned)
    params = a0.strategy_params()
    try:
        hh, mm = params["time_stop"].split(":")
        hard = t0.replace(hour=int(hh), minute=int(mm))
    except Exception:
        hard = bars_day.index[0].normalize().replace(hour=15, minute=40)
    hard = min(hard, bars_day.index[0].normalize().replace(hour=15, minute=40))
    marks = bars_day[(bars_day.index >= t0) & (bars_day.index < hard)]
    marks = marks.iloc[::5]
    exit_reason, exit_time, pnl_pct = "time_stop", None, 0.0
    exit_prem = entry_prem
    for ts, row in marks.iterrows():
        prem = prem_at(ts, float(row["close"]))
        pnl_pct = (prem - entry_prem) / entry_prem
        if pnl_pct <= -0.50:
            exit_reason, exit_prem, exit_time = "stop_loss", prem, ts
            break
        if pnl_pct >= 0.99:
            exit_reason, exit_prem, exit_time = "take_profit", prem, ts
            break
    if exit_reason == "time_stop" and len(marks):
        exit_prem = prem_at(marks.index[-1], float(marks["close"].iloc[-1]))
        pnl_pct = (exit_prem - entry_prem) / entry_prem

    pnl = (exit_prem - entry_prem) * qty
    return {"date": bars_day.index[0].date(), "signal": side,
            "symbol": symbol, "entry": round(price, 2),
            "premium": round(entry_prem, 2), "qty": qty,
            "exit": exit_reason, "exit_time": exit_time,
            "pnl_pct": round(pnl_pct * 100, 1), "pnl": round(pnl, 2)}


def load_alpaca_intraday(days, broker=None):
    """SPY 1-min bars from the Alpaca IEX feed (months of history available
    on the free tier). Returns one ET-naive RTH frame for the whole window."""
    import alpaca_0dte as a0
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    import pandas as pd

    a0.load_env()
    broker = broker or a0.Alpaca0DTEBroker(paper=True)
    start = date.today() - timedelta(days=days)
    req = StockBarsRequest(symbol_or_symbols="SPY", timeframe=TimeFrame.Minute,
                           start=pd.Timestamp(start),
                           end=pd.Timestamp(date.today()) + pd.Timedelta(days=1),
                           feed="iex")
    res = broker.stock_data.get_stock_bars(req)
    df = getattr(res, "df", res)
    if df is None or not len(df):
        return None
    df = df.reset_index()
    ts_col = "timestamp" if "timestamp" in df.columns else df.columns[1]
    df["ts"] = pd.to_datetime(df[ts_col])
    if df["ts"].dt.tz is not None:
        df["ts"] = df["ts"].dt.tz_convert(a0.ny_tz()).dt.tz_localize(None)
    df = df.drop_duplicates("ts").set_index("ts").sort_index()
    df = df.between_time("09:30", "15:59")  # regular session only
    return df[["open", "high", "low", "close", "volume"]]


def load_alpaca_daily(broker=None, symbol="SPY"):
    """Daily closes from Alpaca, indexed by ET date (for any symbol)."""
    import alpaca_0dte as a0
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    import pandas as pd

    a0.load_env()
    broker = broker or a0.Alpaca0DTEBroker(paper=True)
    req = StockBarsRequest(symbol_or_symbols=symbol, timeframe=TimeFrame.Day,
                           start=pd.Timestamp(date.today() - timedelta(days=400)),
                           end=pd.Timestamp(date.today()) + pd.Timedelta(days=1),
                           adjustment="all", feed="iex")
    res = broker.stock_data.get_stock_bars(req)
    df = getattr(res, "df", res)
    if df is None or not len(df):
        return None
    closes = df.reset_index().groupby("timestamp")["close"].last()
    closes.index = pd.to_datetime(closes.index).normalize()
    if getattr(closes.index, "tz", None) is not None:
        closes.index = closes.index.tz_convert("America/New_York") \
            .tz_localize(None)
    return closes


def main():
    parser = argparse.ArgumentParser(description="0DTE momentum sanity backtest")
    parser.add_argument("--days", type=int, default=120,
                        help="calendar days of 1-min history to fetch")
    parser.add_argument("--source", choices=["alpaca", "yfinance"],
                        default="alpaca",
                        help="data source (alpaca = months of 1-min history)")
    args = parser.parse_args()

    if args.source == "alpaca":
        intraday = load_alpaca_intraday(args.days)
        if intraday is None or intraday.empty:
            print("ERROR: could not fetch intraday SPY bars (Alpaca)")
            sys.exit(1)
        daily = load_alpaca_daily()
        vols = {}
        for day in intraday.index.date:
            prior = daily[daily.index < pd.Timestamp(day).normalize()] \
                if daily is not None else None
            vols[day] = a0.realized_vol_annual(prior) if prior is not None \
                and len(prior) else 0.20
    else:
        intraday = load_intraday(args.days)
        if intraday is None or intraday.empty:
            print("ERROR: could not fetch intraday SPY bars (yfinance)")
            sys.exit(1)
        daily = None
        vol = load_daily_vol()
        vols = {}
        for day in intraday.index.date:
            vols[day] = vol
        print("realized vol: %.1f%% (20-day SPY)" % (vol * 100))

    results = []
    for day, bars_day in intraday.groupby(intraday.index.date):
        prior = None
        if daily is not None:
            prior = daily[daily.index < pd.Timestamp(day).normalize()]
        sim = simulate_day(bars_day, vols.get(day, 0.20), prior)
        if sim is None:
            continue
        results.append(sim)
        if sim.get("signal") in ("none", "trend_filtered", "error"):
            print("%s  no signal (cash day%s)" % (day, " - trend filtered"
                  if sim.get("signal") == "trend_filtered" else ""))
            continue
        print("%s  %s %s  entry $%.2f  prem $%.2f x%d  ->  %s  pnl %+.1f%%  %+.0f"
              % (day, sim["signal"].upper(), sim["symbol"], sim["entry"],
                 sim["premium"], sim["qty"], sim["exit"], sim["pnl_pct"],
                 sim["pnl"]))

    traded = [r for r in results if r.get("signal") in ("call", "put")]
    if not traded:
        print("no trades in window")
        return
    wins = [r for r in traded if r["pnl"] > 0]
    losses = [r for r in traded if r["pnl"] <= 0]
    total = sum(r["pnl"] for r in traded)
    avg_win = sum(r["pnl"] for r in wins) / len(wins) if wins else 0
    avg_loss = sum(r["pnl"] for r in losses) / len(losses) if losses else 0
    profit_factor = (sum(r["pnl"] for r in wins) /
                     abs(sum(r["pnl"] for r in losses))
                     if losses and sum(r["pnl"] for r in losses) else 0)
    start_date = traded[0]["date"]
    end_date = traded[-1]["date"]

    # equity curves at $100k start, 50% budget/day, one trade/day max.
    # "with SGOV" variant parks 97% of equity in the T-bill ETF on the days
    # the strategy does not trade (same behavior as the live scheduler).
    sgov = None
    if args.source == "alpaca":
        try:
            sgov = load_alpaca_daily(symbol="SGOV")
        except Exception:
            pass
    sgov_ret = sgov.pct_change() if sgov is not None and len(sgov) else None
    if sgov_ret is not None:
        sgov_ret.index = sgov_ret.index.normalize()  # midnight keys for day lookup

    equity, equity_parked = 100000.0, 100000.0
    peak, peak_parked, max_dd, max_dd_parked = equity, equity, 0.0, 0.0
    curve, carry_days = [], 0
    by_day = {r["date"]: r["pnl"] for r in traded}
    for day in sorted(set(intraday.index.date)):
        pnl = by_day.get(day)
        if pnl is not None:
            equity += pnl
            equity_parked += pnl
        elif sgov_ret is not None:
            r = float(sgov_ret.get(pd.Timestamp(day), 0.0) or 0.0)
            if r:
                equity_parked *= (1.0 + 0.97 * r)
                carry_days += 1
        curve.append(equity)
        peak = max(peak, equity)
        peak_parked = max(peak_parked, equity_parked)
        max_dd = max(max_dd, peak - equity)
        max_dd_parked = max(max_dd_parked, peak_parked - equity_parked)
    print("-" * 80)
    print("trades: %d | wins: %d (%.0f%%) | total P&L: $%+.0f"
          % (len(traded), len(wins), 100.0 * len(wins) / len(traded), total))
    print("avg P&L per trade: $%+.0f (%.2f%% of $100k account)"
          % (total / len(traded), 100.0 * total / len(traded) / 100000.0))
    print("avg win: $%+.0f | avg loss: $%+.0f | profit factor: %.2f"
          % (avg_win, avg_loss, profit_factor))
    print("equity ($100k start, %s -> %s): final $%.0f (%+.1f%%) | "
          "max drawdown $%.0f (%.1f%%)"
          % (start_date, end_date, equity, 100.0 * (equity / 100000.0 - 1),
             max_dd, 100.0 * max_dd / 100000.0))
    if sgov_ret is not None:
        print("equity WITH SGOV carry on %d idle days: final $%.0f "
              "(%+.1f%%) | max drawdown $%.0f (%.1f%%)"
              % (carry_days, equity_parked,
                 100.0 * (equity_parked / 100000.0 - 1),
                 max_dd_parked, 100.0 * max_dd_parked / 100000.0))
    print("longest loss streak: %d | longest win streak: %d"
          % (max_streak(traded, lambda r: r["pnl"] <= 0),
             max_streak(traded, lambda r: r["pnl"] > 0)))

    print("-" * 80)
    print("monthly P&L (trades only):")
    from collections import defaultdict
    by_month = defaultdict(float)
    for r in traded:
        by_month[r["date"].strftime("%Y-%m")] += r["pnl"]
    for month in sorted(by_month):
        n = sum(1 for r in traded if r["date"].strftime("%Y-%m") == month)
        print("  %s: $%+8.0f (%d trades)" % (month, by_month[month], n))


def max_streak(items, predicate):
    best = cur = 0
    for item in items:
        cur = cur + 1 if predicate(item) else 0
        best = max(best, cur)
    return best


if __name__ == "__main__":
    main()

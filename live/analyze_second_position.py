"""
Analysis: would a second instrument (QQQ 0DTE) add value on days when the
SPY signal is absent? Replays the tuned combo-B strategy on QQQ and reports
standalone stats + overlap with the SPY trade days.

Usage:
    python live/analyze_second_position.py [--days 120]
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "live"))

import pandas as pd  # noqa: E402

import alpaca_0dte as a0  # noqa: E402
from backtest_0dte import (  # noqa: E402
    BUDGET, load_alpaca_daily, load_alpaca_intraday,
)
from optimize_0dte import signal, stats  # noqa: E402

SYMBOL = "QQQ"


def daily_closes(symbol):
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    import alpaca_0dte as a0

    a0.load_env()
    broker = a0.Alpaca0DTEBroker(paper=True)
    req = StockBarsRequest(symbol_or_symbols=symbol, timeframe=TimeFrame.Day,
                           start=pd.Timestamp("2026-01-01"),
                           end=pd.Timestamp("2026-12-31"),
                           adjustment="all", feed="iex")
    res = broker.stock_data.get_stock_bars(req)
    df = getattr(res, "df", res).reset_index()
    closes = df.groupby("timestamp")["close"].last()
    closes.index = pd.to_datetime(closes.index)
    if getattr(closes.index, "tz", None) is not None:
        closes.index = closes.index.tz_convert("America/New_York") \
            .tz_localize(None)
    return closes


def qqq_sim(bars_day, prior_closes, params):
    eb = bars_day.between_time("09:30", "10:00")
    if len(eb) < 15:
        return None
    side, price, vwap, mom = signal(eb, params["band"], params["mom_min"])
    if side is None:
        return None
    if params["trend_filter"] and prior_closes is not None \
            and len(prior_closes) >= 20:
        sma20 = float(pd.Series(prior_closes).tail(20).mean())
        if (side == "call" and price < sma20) or \
                (side == "put" and price > sma20):
            return None
    strike = float(round(price))
    day0 = bars_day.index[0].normalize()
    t0 = day0.replace(hour=10, minute=0)
    hard = day0.replace(hour=12, minute=0)
    vol = a0.realized_vol_annual(prior_closes) \
        if prior_closes is not None and len(prior_closes) >= 10 else 0.25

    def prem_at(ts, S):
        T = a0.time_to_close_years(ts, ts.replace(hour=16, minute=0))
        return a0.bs_premium(side, S, strike, T, sigma=vol)

    entry_prem = prem_at(t0, price)
    if entry_prem <= 0:
        return None
    qty = max(1, int(BUDGET / (entry_prem * 100.0)))
    marks = bars_day[(bars_day.index >= t0) & (bars_day.index < hard)]
    marks = marks.iloc[::5]
    exit_reason, exit_prem, pnl_pct = "time_stop", entry_prem, 0.0
    for ts, row in marks.iterrows():
        prem = prem_at(ts, float(row["close"]))
        pnl_pct = (prem - entry_prem) / entry_prem
        if pnl_pct <= params["sl"]:
            exit_reason, exit_prem = "stop_loss", prem
            break
        if pnl_pct >= params["tp"]:
            exit_reason, exit_prem = "take_profit", prem
            break
    if exit_reason == "time_stop" and len(marks):
        exit_prem = prem_at(marks.index[-1], float(marks["close"].iloc[-1]))
        pnl_pct = (exit_prem - entry_prem) / entry_prem
    return {"date": day0.date(), "pnl": (exit_prem - entry_prem) * qty}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=120)
    args = parser.parse_args()

    print("fetching %s 1-min bars..." % SYMBOL)
    intraday = load_alpaca_intraday(args.days)
    qqq = intraday  # reuses the SPY loader, but refetch below via raw call
    from backtest_0dte import load_alpaca_intraday as _spy_loader
    spy = _spy_loader(args.days)

    # QQQ bars via the same loader would return SPY - fetch explicitly
    a0.load_env()
    broker = a0.Alpaca0DTEBroker(paper=True)
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    res = broker.stock_data.get_stock_bars(StockBarsRequest(
        symbol_or_symbols=SYMBOL, timeframe=TimeFrame.Minute,
        start=pd.Timestamp(pd.Timestamp("today") - pd.Timedelta(days=args.days)),
        end=pd.Timestamp("today") + pd.Timedelta(days=1), feed="iex"))
    df = getattr(res, "df", res).reset_index()
    df["ts"] = pd.to_datetime(df["timestamp"])
    df["ts"] = df["ts"].dt.tz_convert(a0.ny_tz()).dt.tz_localize(None)
    qqq = df.set_index("ts").sort_index().between_time("09:30", "15:59")
    qqq = qqq[["open", "high", "low", "close", "volume"]]

    spy_daily = load_alpaca_daily()
    qqq_daily = daily_closes(SYMBOL)

    params = {"band": 0.001, "mom_min": 0.0, "tp": 0.99, "sl": -0.50,
              "trend_filter": True}

    spy_trades, qqq_trades = [], []
    for day, bars_day in spy.groupby(spy.index.date):
        prior = spy_daily[spy_daily.index < pd.Timestamp(day).normalize()]
        t = qqq_sim(bars_day, prior, params)  # same logic; used for SPY too
        if t:
            spy_trades.append(t)
    for day, bars_day in qqq.groupby(qqq.index.date):
        prior = qqq_daily[qqq_daily.index < pd.Timestamp(day).normalize()]
        t = qqq_sim(bars_day, prior, params)
        if t:
            qqq_trades.append(t)

    s_spy, s_qqq = stats(spy_trades), stats(qqq_trades)
    spy_days = set(t["date"] for t in spy_trades)
    qqq_days = set(t["date"] for t in qqq_trades)
    both = spy_days & qqq_days
    extra = qqq_days - spy_days

    print("-" * 80)
    print("SPY combo-B  : n=%d win=%.0f%% pnl=%+.0f pf=%.2f maxDD=%.0f"
          % (s_spy["n"], s_spy["win"], s_spy["pnl"], s_spy["pf"], s_spy["dd"]))
    print("QQQ combo-B  : n=%d win=%.0f%% pnl=%+.0f pf=%.2f maxDD=%.0f"
          % (s_qqq["n"], s_qqq["win"], s_qqq["pnl"], s_qqq["pf"], s_qqq["dd"]))
    print("trade days   : SPY %d | QQQ %d | both %d | QQQ-only %d"
          % (len(spy_days), len(qqq_days), len(both), len(extra)))
    half = sorted(spy_days | qqq_days)[len(spy_days | qqq_days) // 2]
    extra_hl = [t for t in qqq_trades if t["date"] in extra]
    h0 = [t for t in extra_hl if t["date"] <= half]
    h1 = [t for t in extra_hl if t["date"] > half]
    print("QQQ-only days (incremental): %d | P&L first half %+.0f (%d) | "
          "second half %+.0f (%d)"
          % (len(extra_hl), sum(t["pnl"] for t in h0), len(h0),
             sum(t["pnl"] for t in h1), len(h1)))
    print("-" * 80)


if __name__ == "__main__":
    main()

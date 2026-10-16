"""
Reference-strategy study: how classic PUBLICLY DOCUMENTED trading rules
compare on SPY daily data. These are simple, published rules (not invented
here); each is run on the same 6-year window with monthly rebalancing
(except buy-and-hold). They serve as benchmark references for the paper
trading study next to Ult-Hybrid (multi-factor) and the 0DTE strategy.

Strategies:
    B&H          buy and hold SPY
    SMA200       Meb Faber 200-day timing: 100% SPY when close > 200d SMA
                 else T-bills (SGOV carry ~3.6%)
    50/200       golden/death cross: long when 50d SMA > 200d SMA else cash
    Mom12        time-series momentum: 100% SPY if 12m return > 0 else cash
    RSI2         Connors RSI(2) mean reversion: buy 1% below 5d SMA when
                 RSI(2) < 5, exit when close >= 5d SMA
    VolTarget    Moreira/Muir volatility targeting: scale SPY exposure to
                 hit 15% annualized vol using 20d realized vol (capped 1.5x)

Usage:
    python live/analyze_reference_strategies.py
"""

import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "live"))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import alpaca_0dte as a0  # noqa: E402
from backtest_0dte import load_alpaca_daily  # noqa: E402

RF = 0.036     # T-bill rate used as the cash return and Sharpe risk-free
CASH = RF / 252.0


def metrics(equity):
    equity = equity.dropna()
    rets = equity.pct_change().dropna()
    days = len(rets)
    if days < 20 or equity.iloc[0] <= 0:
        return dict(cagr=0.0, vol=0.0, sharpe=0.0, mdd=0.0, end=0.0)
    total = equity.iloc[-1] / equity.iloc[0] - 1
    ann = (1 + total) ** (252 / days) - 1 if total > -1 else -1.0
    vol = rets.std() * math.sqrt(252)
    sharpe = (ann - RF) / vol if vol else 0.0
    peak = equity.cummax()
    dd = ((equity - peak) / peak).min()
    return dict(cagr=ann, vol=vol, sharpe=sharpe, mdd=dd, end=equity.iloc[-1])


def run(closes, name, weights, rebalance="monthly"):
    """weights: pd.Series of target SPY weight (0..1.5), index = dates."""
    c = closes.reindex(weights.index.union(closes.index)).ffill()
    w = weights.reindex(c.index).ffill().fillna(0.0).clip(0.0, 1.5)
    if rebalance == "monthly":
        w = w.resample("ME").last().reindex(c.index).ffill()
    rets = c.pct_change().fillna(0.0)
    w = w.fillna(0.0)
    strat = w.shift(1).fillna(0.0) * rets + \
        (1 - w.shift(1).fillna(0.0)) * CASH
    equity = (1 + strat.fillna(0.0)).cumprod() * 100000.0
    return name, metrics(equity)


def load_long_daily():
    """SPY daily closes from the Alpaca IEX feed (full free history)."""
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame

    a0.load_env()
    broker = a0.Alpaca0DTEBroker(paper=True)
    req = StockBarsRequest(symbol_or_symbols="SPY", timeframe=TimeFrame.Day,
                           start=pd.Timestamp("2019-01-01"),
                           end=pd.Timestamp("today") + pd.Timedelta(days=1),
                           adjustment="all", feed="iex")
    res = broker.stock_data.get_stock_bars(req)
    df = getattr(res, "df", res).reset_index()
    closes = df.groupby("timestamp")["close"].last()
    closes.index = pd.to_datetime(closes.index)
    closes.index = closes.index.tz_convert("America/New_York") \
        .tz_localize(None).normalize()
    return closes


def main():
    closes = load_long_daily()
    closes = closes["2020-07-27":].dropna()
    print("SPY daily bars: %s -> %s (%d bars)" %
          (closes.index[0].date(), closes.index[-1].date(), len(closes)))

    sma200 = closes.rolling(200).mean()
    sma50 = closes.rolling(50).mean()
    mom12 = closes.pct_change(252)
    rsi2 = 100 - 100 / (1 +
        closes.diff().clip(lower=0).rolling(2).mean() /
        (-closes.diff().clip(upper=0).rolling(2).mean()).replace(0, np.nan))

    results = []
    results.append(run(closes, "Buy & Hold SPY", pd.Series(1.0, index=closes.index)))
    results.append(run(closes, "200d SMA timing (Faber)",
                       (closes > sma200).astype(float)))
    results.append(run(closes, "50/200 golden cross",
                       (sma50 > sma200).astype(float)))
    results.append(run(closes, "12m momentum (switch)",
                       (mom12 > 0).astype(float)))

    # RSI(2) mean reversion: signal when RSI(2)<5 and price < 5d SMA*0.99
    sma5 = closes.rolling(5).mean()
    entry = (rsi2 < 5) & (closes < sma5 * 0.99)
    exit_ = closes >= sma5
    state = 0.0
    w_rsi = []
    for i, idx in enumerate(closes.index):
        if entry.iloc[i]:
            state = 1.0
        elif exit_.iloc[i]:
            state = 0.0
        w_rsi.append(state)
    results.append(run(closes, "RSI(2) mean reversion",
                       pd.Series(w_rsi, index=closes.index)))

    # Volatility targeting: weight = 0.15 / 20d realized vol, capped 1.5
    vol20 = closes.pct_change().rolling(20).std() * math.sqrt(252)
    w_vol = (0.15 / vol20).clip(upper=1.5).fillna(1.0)
    results.append(run(closes, "Vol targeting 15% (M&M)",
                       w_vol, rebalance="monthly"))

    print("-" * 92)
    print("%-26s %8s %8s %8s %10s %9s" %
          ("strategy", "CAGR", "vol", "Sharpe", "maxDD", "final$"))
    print("-" * 92)
    for name, m in results:
        print("%-26s %7.1f%% %7.1f%% %8.2f %9.1f%% %8.0f" %
              (name, m["cagr"] * 100, m["vol"] * 100, m["sharpe"],
               m["mdd"] * 100, m["end"]))
    print("-" * 92)
    print("cash rate used: %.1f%% | window includes 2020 covid crash, 2022 "
          "bear, 2023-25 bull" % (RF * 100))


if __name__ == "__main__":
    main()

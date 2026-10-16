"""
Regime-switch comparison for the Ult-* strategies (Ult-Yield, Ult-VIX,
Ult-200SMA).

Each strategy switches between a Growth sleeve (top-5 momentum + top-5
market cap) and a Defensive sleeve (top-5 low-vol + top-5 dividend). Three
regime rules are compared per strategy on the full 2004-2026 cached data:

    current      the strategy's own binary trigger
                 (Ult-Yield: T10Y2Y <= 0 / Ult-VIX: VIX > 20 /
                  Ult-200SMA: SPY < 200d SMA)
    golden cross SPY 50d SMA < 200d SMA -> defensive (binary)
    vol target   continuous: growth weight = min(1, 15% / SPY 20d realized
                 vol); the rest in the defensive sleeve

Portfolio accounting mirrors backtest_engine.simulate_portfolio exactly
(monthly rebalance, signal at month-end close, weights from next day).

Usage:
    python live/analyze_ult_regimes.py
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from backtest_engine import (  # noqa: E402
    compute_equal_weights, compute_metrics, get_base_company_ticker,
    get_rebalance_dates, get_universe, select_top_n_by_high_dividend,
    select_top_n_by_low_volatility, select_top_n_by_market_cap,
    select_top_n_by_momentum, simulate_benchmark,
)

START, END = "2004-01-01", "2026-08-12"
PRICES_CACHE = ROOT / "cache" / \
    "prices_ef31a881ccf054194de4d795f57a1710.csv"
DIVIDENDS_CACHE = ROOT / "cache" / \
    "dividends_ef31a881ccf054194de4d795f57a1710.csv"
MACRO_CACHE = ROOT / "cache" / "macro_T10Y2Y.csv"
VOL_TARGET = 0.15  # annualized vol target for the growth sleeve


def load_data():
    prices = pd.read_csv(PRICES_CACHE, index_col=0, parse_dates=True)
    dividends = pd.read_csv(DIVIDENDS_CACHE, index_col=0, parse_dates=True)
    macro = pd.read_csv(MACRO_CACHE, index_col=0, parse_dates=True)
    from backtest_engine import fetch_shares_outstanding
    universe = get_universe("sp500")
    available = [t for t in universe if t in prices.columns]
    shares = fetch_shares_outstanding(available)
    return prices, dividends, macro, shares, available


def growth_sleeve(prices, shares, date):
    p = select_top_n_by_momentum(prices, date, 5)
    q = select_top_n_by_market_cap(prices, shares, date, 5)
    out, seen = [], set()
    for t in p + q:
        base = get_base_company_ticker(t)
        if base not in seen:
            out.append(t)
            seen.add(base)
    return out


def defensive_sleeve(prices, dividends, date):
    p = select_top_n_by_low_volatility(prices, date, 5)
    q = select_top_n_by_high_dividend(prices, dividends, date, 5)
    out, seen = [], set()
    for t in p + q:
        base = get_base_company_ticker(t)
        if base not in seen:
            out.append(t)
            seen.add(base)
    return out


def build_weights(prices, shares, dividends, date, g_pct):
    weights = {}
    growth = growth_sleeve(prices, shares, date)
    defensive = defensive_sleeve(prices, dividends, date)
    if g_pct > 0 and growth:
        w = g_pct / len(growth)
        for t in growth:
            weights[t] = weights.get(t, 0.0) + w
    d_pct = 1.0 - g_pct
    if d_pct > 0 and defensive:
        w = d_pct / len(defensive)
        for t in defensive:
            weights[t] = weights.get(t, 0.0) + w
    return weights


def make_regime(kind, spy, macro=None, vix=None):
    """Returns g_pct(date) function for the regime rule."""
    sma50 = spy.rolling(50).mean()
    sma200 = spy.rolling(200).mean()
    vol20 = spy.pct_change().rolling(20).std() * np.sqrt(252)

    if kind == "yield":
        def fn(date):
            s = macro.loc[:date, "T10Y2Y"].dropna()
            risk_on = not (len(s) and s.iloc[-1] <= 0)
            return 1.0 if risk_on else 0.0
    elif kind == "vix":
        def fn(date):
            s = vix.loc[:date].dropna()
            risk_on = not (len(s) and s.iloc[-1] > 20)
            return 1.0 if risk_on else 0.0
    elif kind == "200sma":
        def fn(date):
            s = spy.loc[:date].dropna()
            risk_on = len(s) < 200 or s.iloc[-1] >= s.tail(200).mean()
            return 1.0 if risk_on else 0.0
    elif kind == "golden":
        def fn(date):
            s50, s200 = sma50.loc[:date].dropna(), sma200.loc[:date].dropna()
            risk_on = len(s50) == 0 or len(s200) == 0 or s50.iloc[-1] >= s200.iloc[-1]
            return 1.0 if risk_on else 0.0
    elif kind == "voltarget":
        def fn(date):
            v = vol20.loc[:date].dropna()
            g = 1.0 if v.empty else min(1.0, VOL_TARGET / v.iloc[-1])
            return float(g)
    return fn


def simulate(prices, shares, dividends, rebalance_dates, g_pct_fn):
    """Mirror of backtest_engine.simulate_portfolio with a weights function."""
    daily_returns = prices.pct_change().fillna(0)
    portfolio_values = pd.Series(index=prices.index, dtype=float)
    current_value = 10000.0
    current_weights = {}
    current_tickers = []

    for i, date in enumerate(prices.index):
        if date in rebalance_dates:
            if current_tickers:
                day_return = 0.0
                for t in current_tickers:
                    if t in daily_returns.columns:
                        ret = daily_returns.loc[date, t]
                        if pd.notna(ret):
                            day_return += current_weights.get(t, 0) * ret
                current_value *= (1 + day_return)
            weights = build_weights(prices, shares, dividends, date,
                                    g_pct_fn(date))
            if weights:
                current_weights = weights
                current_tickers = list(current_weights.keys())

        if not current_tickers:
            portfolio_values.iloc[i] = current_value
            continue
        if date in rebalance_dates:
            portfolio_values.iloc[i] = current_value
        else:
            day_return = 0.0
            for t in current_tickers:
                if t in daily_returns.columns:
                    ret = daily_returns.loc[date, t]
                    if pd.notna(ret):
                        day_return += current_weights.get(t, 0) * ret
            current_value *= (1 + day_return)
            portfolio_values.iloc[i] = current_value
    return portfolio_values


def main():
    prices, dividends, macro, shares, available = load_data()
    universe_prices = prices[available]
    spy = prices["SPY"]
    vix = prices["^VIX"]
    rebalance_dates = [d for d in get_rebalance_dates(prices.index, "monthly")
                       if pd.Timestamp(START) <= d <= pd.Timestamp(END)]

    strategies = {
        "Ult-Yield": "yield",
        "Ult-VIX": "vix",
        "Ult-200SMA": "200sma",
    }
    variants = {
        "current trigger": None,      # filled below with the strategy's own
        "golden cross": make_regime("golden", spy),
        "vol target": make_regime("voltarget", spy),
    }

    bench = simulate_benchmark(spy[START:END])

    print("-" * 100)
    print("SPY buy&hold 2004-2026: %s" % (
        "total %+.1f%% | ann %+.1f%% | maxDD %.1f%% | Sharpe %.2f | vol %.1f%%"
        % (compute_metrics(bench)["total_return_pct"],
           compute_metrics(bench)["annualized_return_pct"],
           compute_metrics(bench)["max_drawdown_pct"],
           compute_metrics(bench)["sharpe_ratio"],
           compute_metrics(bench)["volatility_pct"])))
    print("-" * 100)
    print("%-14s %-18s %11s %8s %9s %8s %8s" %
          ("strategy", "regime rule", "total", "annual", "maxDD",
           "Sharpe", "vol"))
    print("-" * 100)

    for name, kind in strategies.items():
        variants["current trigger"] = make_regime(kind, spy, macro, vix)
        for vname, fn in variants.items():
            values = simulate(universe_prices, shares, dividends,
                              rebalance_dates, fn)
            m = compute_metrics(values)
            print("%-14s %-18s %+10.1f%% %+7.1f%% %8.1f%% %8.2f %7.1f%%"
                  % (name, vname, m["total_return_pct"],
                     m["annualized_return_pct"], m["max_drawdown_pct"],
                     m["sharpe_ratio"], m["volatility_pct"]))
        print("-" * 100)


if __name__ == "__main__":
    main()

"""Local validation for quantconnect/ult_hybrid.py with a mocked QC API.

Run: python quantconnect/_validate.py
"""

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from _mock_qc import FakeSymbol, QCAlgorithm, install_mock  # noqa: E402
install_mock()

STRATEGY_PATH = ROOT / "ult_hybrid.py"
spec = importlib.util.spec_from_file_location("ult_hybrid_qc", STRATEGY_PATH)
strategy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(strategy)

# ---------------------------------------------------------------------------
# Synthetic universe with known properties (same design as blueshift validation)
# ---------------------------------------------------------------------------
tickers = strategy.SP500_TICKERS[:]
forced = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "GOOG", "VZ", "KO",
          "XOM", "JNJ", "PFE", "T", "BRK.B", "TSLA", "META"]
for t in forced:
    if t not in tickers:
        tickers.append(t)

rng = np.random.default_rng(7)
n_days = 400
dates = pd.bdate_range(end=pd.Timestamp("2024-02-29"), periods=n_days)
price = pd.DataFrame(index=dates)
for i, t in enumerate(tickers):
    drift = 0.0005 * (1 + (i % 7) / 20.0)
    vol = 0.015 + (i % 5) * 0.004
    shocks = rng.normal(drift, vol, n_days)
    base = 50.0 + (i % 40) * 8.0
    price[t] = base * np.exp(np.cumsum(shocks))

defensive_names = ["VZ", "KO", "XOM", "JNJ", "PFE", "T"]
strategy.DIVIDEND_YIELD = {}
for t in defensive_names:
    price[t] = 80.0 * np.exp(np.cumsum(rng.normal(0.0001, 0.003, n_days)))
    strategy.DIVIDEND_YIELD[t] = 0.06

strategy.SHARES_OUTSTANDING = {}
for t in tickers:
    strategy.SHARES_OUTSTANDING[t] = 1e8
strategy.SHARES_OUTSTANDING["GOOGL"] = 1.4e10
strategy.SHARES_OUTSTANDING["GOOG"] = 1.4e10
strategy.SHARES_OUTSTANDING["AAPL"] = 2e10
strategy.SHARES_OUTSTANDING["MSFT"] = 1.9e10
strategy.SHARES_OUTSTANDING["NVDA"] = 1.8e10
strategy.SHARES_OUTSTANDING["AMZN"] = 1.5e10

spy = pd.Series(300.0 + np.arange(n_days) * 0.05, index=dates)
price["SPY"] = spy


def make_algo(include_current_day=True, today=None):
    """Build an algorithm with the mock wired to the synthetic data.

    History mimics LEAN: bars are tz-aware UTC timestamps (16:00 ET of each
    date) and, if include_current_day, a final row for `today` is appended
    (an in-progress bar) which the strategy must drop.
    """
    algo = strategy.UltHybrid()
    algo.initialize()
    wide = price.copy()
    idx_utc = wide.index.tz_localize("America/New_York").tz_convert("UTC")
    wide.index = idx_utc
    if include_current_day:
        today_ts = pd.Timestamp(today) if today is not None else idx_utc[-1] + pd.Timedelta(days=1)
        today_ts = pd.Timestamp(today_ts)
        if today_ts.tzinfo is None:
            today_ts = today_ts.tz_localize("America/New_York").tz_convert("UTC")
        new_row = wide.iloc[-1].copy()
        new_row.name = today_ts
        wide = pd.concat([wide, new_row.to_frame().T])
    algo._price_df = wide
    algo.time = (pd.Timestamp(today) if today is not None else idx_utc[-1] + pd.Timedelta(days=1))
    if algo.time.tzinfo is None:
        algo.time = algo.time.tz_localize("America/New_York").tz_convert("UTC")
    return algo


def targets_of(algo):
    return {t: w for t, w in algo._orders if w > 0}


strategy.RISK_SCORES["20240301"] = 25.0

# ---------------------------------------------------------------------------
# A: risk score < 40 -> 100% growth
# ---------------------------------------------------------------------------
algo = make_algo()
algo.rebalance()
w = targets_of(algo)
z = {t for t, w in algo._orders if w == 0}
print("A: total", round(sum(w.values()), 4), "names", sorted(w)[:6], "| coverage log:",
      [l for l in algo._log if "coverage" in l])
assert abs(sum(w.values()) - 1.0) < 1e-6
assert "GOOGL" in w and "GOOG" not in w, "GOOG/GOOGL dedup failed"
assert len(w) >= 8

# ---------------------------------------------------------------------------
# B: score 40-60 -> 50/50
# ---------------------------------------------------------------------------
strategy.RISK_SCORES["20240301"] = 50.0
algo = make_algo()
algo.rebalance()
w = targets_of(algo)
growth_part = sum(p for t, p in w.items() if t not in defensive_names)
defensive_part = sum(p for t, p in w.items() if t in defensive_names)
print("B: growth", round(growth_part, 4), "defensive", round(defensive_part, 4),
      "all:", {k: round(v, 4) for k, v in w.items()})
assert abs(growth_part - 0.5) < 1e-6, "growth sleeve must get exactly 50%"
assert len([t for t in w if t in defensive_names]) == len(defensive_names), \
    "all defensive names should be held"

# ---------------------------------------------------------------------------
# C: emergency brake (SPY below SMA) -> 100% defensive
# ---------------------------------------------------------------------------
strategy.RISK_SCORES["20240301"] = 50.0
algo = make_algo()
declining = price["SPY"].copy()
declining.iloc[-200:] = 300.0 - np.arange(200) * 0.02
algo._price_df["SPY"] = declining
algo.rebalance()
w = targets_of(algo)
held_def = [t for t in w if t in defensive_names]
print("C: total", round(sum(w.values()), 3), "defensive held", len(held_def))
assert abs(sum(w.values()) - 1.0) < 1e-6
assert len(held_def) == len(defensive_names), "brake should hold only defensive sleeve"

# ---------------------------------------------------------------------------
# D: current-day bar is dropped (no look-ahead)
# ---------------------------------------------------------------------------
strategy.RISK_SCORES["20240301"] = 25.0
algo_no_today = make_algo(include_current_day=False)
algo_no_today.rebalance()
w_ref = targets_of(algo_no_today)

algo_with_today = make_algo(include_current_day=True)
# make the in-progress bar wildly different so look-ahead would be detectable
algo_with_today._price_df.iloc[-1, :] *= 2.0
algo_with_today.rebalance()
w_dropped = targets_of(algo_with_today)
same = set(w_ref) == set(w_dropped) and all(
    abs(w_ref[t] - w_dropped.get(t, 0)) < 1e-9 for t in w_ref)
print("D: targets identical with/without current-day bar:", same)
assert same, "current-day bar must be dropped before computing signals"

# ---------------------------------------------------------------------------
# E: warm-up (short history) -> momentum/low-vol empty, still trades
# ---------------------------------------------------------------------------
algo = make_algo()
short = price.iloc[-50:]
algo._price_df = short
algo.rebalance()
w = targets_of(algo)
print("E: warm-up trades", len(w), "names")
assert len(w) >= 1

# ---------------------------------------------------------------------------
# F: positions not in targets are closed out
# ---------------------------------------------------------------------------
strategy.RISK_SCORES["20240301"] = 25.0
algo = make_algo()
algo.portfolio.set_invested(FakeSymbol("VICI"), True)
algo.portfolio.set_invested(FakeSymbol("NVDA"), True)
algo.rebalance()
zeroed = {t for t, w in algo._orders if w == 0}
print("F: zeroed:", sorted(zeroed))
assert "VICI" in zeroed, "non-target position must be closed"
assert "NVDA" not in zeroed or "NVDA" in targets_of(algo), "target position must be kept"

print("ALL CHECKS PASSED")

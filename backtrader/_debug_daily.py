"""Day-by-day comparison of the backtrader vs local-engine equity curves for
a specific month, to localize the divergence source."""

import csv
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "blueshift"))

import _mock_blueshift  # noqa: E402
_mock_blueshift.install_mock()

import pandas as pd  # noqa: E402
import backtest_engine as be  # noqa: E402

spec = importlib.util.spec_from_file_location("uh", ROOT / "blueshift" / "ult_hybrid.py")
uh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(uh)

START, END = "2020-01-01", "2026-08-07"

prices = pd.read_csv(ROOT / "cache" / "prices_e958659260f689ee3fc54788815cddbe.csv",
                     index_col=0, parse_dates=True).loc[:END]
divs = pd.read_csv(ROOT / "cache" / "dividends_e958659260f689ee3fc54788815cddbe.csv",
                   index_col=0, parse_dates=True)
sp500 = [t for t in uh.SP500_TICKERS if t in prices.columns]
spy = prices["SPY"]
universe = prices[sp500]
divs = divs.reindex(columns=universe.columns).fillna(0.0)
rebal = [d for d in be.get_rebalance_dates(prices.index, "monthly")
         if pd.Timestamp(START) <= d <= pd.Timestamp(END)]
with open(ROOT / "dashboard" / "risk_kpi.json") as f:
    kpi = json.load(f)
scores = pd.Series(kpi["composite"], index=pd.to_datetime(kpi["dates"]))
with open(ROOT / "cache" / "shares_outstanding.json") as f:
    raw = json.load(f)
shares = {t: float(raw[t]) for t in sp500 if t in raw and raw[t]}

vals, log = be.simulate_portfolio(
    prices=universe, shares=shares, rebalance_dates=rebal,
    selection_rule="ult_hybrid", n=10, weighting="equal",
    starting_value=100000.0, dividends=divs,
    benchmark_prices=spy, risk_kpi_scores=scores)
local = vals.loc[START:END].dropna()

bt = pd.read_csv(ROOT / "backtrader" / "results" / "equity_curve.csv",
                 index_col=0, parse_dates=True)["value"]

month = "2020-05"
a = local.loc[month]
b = bt.loc[month]
comp = pd.DataFrame({"local": a, "bt": b}).dropna()
comp["lret"] = comp["local"].pct_change()
comp["bret"] = comp["bt"].pct_change()
comp["diff"] = comp["bret"] - comp["lret"]
print("monthly: local %.4f | bt %.4f" % (a.iloc[-1] / a.iloc[0] - 1,
                                         b.iloc[-1] / b.iloc[0] - 1))
print("days where |daily diff| > 0.002:")
print(comp[comp["diff"].abs() > 0.002][["lret", "bret", "diff"]].to_string())
print("rebalance dates this month:", [d for d in rebal
                                      if d.strftime("%Y-%m") == month])

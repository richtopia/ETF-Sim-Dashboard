"""Compare the backtrader port against the local engine with the SAME
selection to isolate backtrader's execution effects.

Run: python backtrader/_compare_local.py [--sleeve static|ttm]
"""

import argparse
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

parser = argparse.ArgumentParser()
parser.add_argument("--sleeve", choices=["static", "ttm"], default="static")
args = parser.parse_args()

spec = importlib.util.spec_from_file_location("uh", ROOT / "blueshift" / "ult_hybrid.py")
uh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(uh)

if args.sleeve == "static":
    def static_yield_selector(prices, dividends, date, n):
        """Same high-dividend selection as the static-sleeve port runs."""
        price_slice = prices.loc[:date]
        if price_slice.empty:
            return []
        latest = price_slice.iloc[-1]
        valid = latest[latest > 0]
        ranked = sorted(valid.index,
                        key=lambda t: uh.DIVIDEND_YIELD.get(t, 0.0),
                        reverse=True)
        return ranked[:n]

    be.select_top_n_by_high_dividend = static_yield_selector

START = "2020-01-01"
END = "2026-08-07"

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
vals = vals.loc[START:END].dropna()
local_ret = (vals.iloc[-1] / vals.iloc[0] - 1) * 100
local_m = vals.resample("ME").last().pct_change().dropna()
local_hold = {h["date"]: {x["ticker"] for x in h["holdings"] if x["weight"] > 0}
              for h in log}

bt_eq = pd.read_csv(ROOT / "backtrader" / "results" / "equity_curve.csv",
                    index_col=0, parse_dates=True)["value"]
bt_ret = (bt_eq.iloc[-1] / bt_eq.iloc[0] - 1) * 100
bt_m = bt_eq.resample("ME").last().pct_change().dropna()
bt_hold = {}
with open(ROOT / "backtrader" / "results" / "holdings_log.csv") as f:
    for row in csv.DictReader(f):
        bt_hold[row["date"]] = set(h.split("=")[0] for h in row["holdings"].split(";"))

comp = pd.DataFrame({"local": local_m, "bt": bt_m}).dropna()
comp["diff"] = comp["bt"] - comp["local"]
print("local engine (%s-yield sleeve): %.1f%%" % (args.sleeve, local_ret))
print("backtrader port                 : %.1f%%" % bt_ret)
print("monthly return correlation      : %.4f" % comp["local"].corr(comp["bt"]))
print("months bt better / local better : %d / %d"
      % (int((comp["diff"] > 0).sum()), int((comp["diff"] < 0).sum())))
print("largest monthly divergences (bt - local):")
for d, v in comp["diff"].abs().nlargest(8).items():
    print("  %s  %+.4f" % (d.strftime("%Y-%m"), comp["diff"][d]))

diffs = total = 0
for d in sorted(bt_hold):
    ym = d[:7]
    lk = next((k for k in local_hold if k.startswith(ym)), None)
    if lk is None:
        continue
    total += 1
    if local_hold[lk] != bt_hold[d]:
        diffs += 1
        print("  holdings differ", ym,
              "| local-only:", sorted(local_hold[lk] - bt_hold[d])[:6],
              "| bt-only:", sorted(bt_hold[d] - local_hold[lk])[:6])
print("months with different holdings    : %d/%d" % (diffs, total))

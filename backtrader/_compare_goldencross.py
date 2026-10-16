"""Compare the Ult-GoldenCross backtrader port against the local engine
(backtest_engine.select_ult_goldencross) over the same window and inputs.

Both sides use the same cached prices / shares / static dividend yields and
the same SPY series for the golden-cross regime, so holdings should be
identical and equity curves nearly identical; any remaining differences are
execution effects (share rounding, cash drag, fill timing).

Run: python backtrader/_compare_goldencross.py
"""

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backtrader"))
sys.path.insert(0, str(ROOT / "blueshift"))

import _mock_blueshift  # noqa: E402
_mock_blueshift.install_mock()

import pandas as pd  # noqa: E402
import backtest_engine as be  # noqa: E402

# local-engine side: use the same static dividend-yield sleeve the backtrader
# port runs by default (mirrors _compare_local.py)
spec = importlib.util.spec_from_file_location("uh", ROOT / "blueshift" / "ult_hybrid.py")
uh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(uh)


def static_yield_selector(prices, dividends, date, n):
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
sp500 = [t for t in uh.SP500_TICKERS if t in prices.columns]
spy = prices["SPY"]
universe = prices[sp500]
rebal = [d for d in be.get_rebalance_dates(prices.index, "monthly")
         if pd.Timestamp(START) <= d <= pd.Timestamp(END)]
with open(ROOT / "cache" / "shares_outstanding.json") as f:
    raw = json.load(f)
shares = {t: float(raw[t]) for t in sp500 if t in raw and raw[t]}

vals, log = be.simulate_portfolio(
    prices=universe, shares=shares, rebalance_dates=rebal,
    selection_rule="ult_goldencross", n=10, weighting="equal",
    starting_value=100000.0, dividends=None,
    benchmark_prices=spy)
vals = vals.loc[START:END].dropna()
local_ret = (vals.iloc[-1] / vals.iloc[0] - 1) * 100
local_m = vals.resample("ME").last().pct_change().dropna()
local_hold = {h["date"]: {x["ticker"] for x in h["holdings"] if x["weight"] > 0}
              for h in log}
# regime (defensive?) computed independently from the SPY 50/200 SMA
sma50 = spy.rolling(50).mean()
sma200 = spy.rolling(200).mean()
regime_def = {(d.strftime("%Y-%m-%d")): bool(
    sma50.loc[:d].iloc[-1] < sma200.loc[:d].iloc[-1])
    for d in rebal}

# backtrader side
spec2 = importlib.util.spec_from_file_location(
    "ugc", ROOT / "backtrader" / "ult_goldencross_bt.py")
ugc = importlib.util.module_from_spec(spec2)
sys.modules["ugc"] = ugc
spec2.loader.exec_module(ugc)
bt_vals, bt_log, bt_metrics, _ = ugc.run_backtest(
    start=START, end=END, cash=100000.0, quiet=True)
bt_ret = (bt_vals.iloc[-1] / bt_vals.iloc[0] - 1) * 100
bt_m = bt_vals.resample("ME").last().pct_change().dropna()
bt_hold = {h["date"]: {t for t, w in h["holdings"]} for h in bt_log}
bt_def = {h["date"]: h["defensive_pct"] >= 0.5 for h in bt_log}

comp = pd.DataFrame({"local": local_m, "bt": bt_m}).dropna()
comp["diff"] = comp["bt"] - comp["local"]
print("local engine      : %.2f%%  (start $100k)" % local_ret)
print("backtrader port   : %.2f%%  (start $100k)" % bt_ret)
print("monthly return correlation : %.4f" % comp["local"].corr(comp["bt"]))
print("months bt better / local better : %d / %d"
      % (int((comp["diff"] > 0).sum()), int((comp["diff"] < 0).sum())))
print("mean |monthly diff|            : %.4f" % comp["diff"].abs().mean())
print("largest monthly divergences (bt - local):")
for d, v in comp["diff"].abs().nlargest(8).items():
    print("  %s  %+.4f" % (d.strftime("%Y-%m"), comp["diff"][d]))

diffs = total = regime_diffs = 0
for d in sorted(bt_hold):
    ym = d[:7]
    lk = next((k for k in local_hold if k.startswith(ym)), None)
    if lk is None:
        continue
    total += 1
    if regime_def.get(d, False) != bt_def.get(d, False):
        regime_diffs += 1
    if local_hold[lk] != bt_hold[d]:
        diffs += 1
        print("  holdings differ", ym,
              "| local-only:", sorted(local_hold[lk] - bt_hold[d])[:6],
              "| bt-only:", sorted(bt_hold[d] - local_hold[lk])[:6])
print("months with different holdings : %d/%d" % (diffs, total))
print("months with different regime   : %d/%d" % (regime_diffs, total))

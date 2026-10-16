"""Ult-Hybrid validation runner (backtrader).

Scenarios:
  long_ttm_0x   2009-07-01 -> 2026-08-07, TTM-dividend sleeve, zero costs
  long_ttm_2x   same, commission+slippage 20 bps per side (2x baseline)
  long_static_2x static-yield sleeve, 2x costs
  mid_ttm_0x   2020-01-01 -> 2026-08-07, TTM sleeve, zero costs (cross-check)

Run: python backtrader/validate_strategy.py --scenario long_ttm_0x
"""

import argparse
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import importlib.util  # noqa: E402
spec = importlib.util.spec_from_file_location("ubt", ROOT / "ult_hybrid_bt.py")
ubt = importlib.util.module_from_spec(spec)
sys.modules["ubt"] = ubt
spec.loader.exec_module(ubt)

from backtest_engine import compute_metrics  # noqa: E402

DATA = ROOT.parent / "cache" / "prices_e958659260f689ee3fc54788815cddbe.csv"
RESULTS = ROOT / "results"

SCENARIOS = {
    "long_ttm_0x": dict(start="2009-07-01", end="2026-08-07", ttm=True,
                        commission=0.0, slippage=0.0),
    "long_ttm_2x": dict(start="2009-07-01", end="2026-08-07", ttm=True,
                        commission=0.002, slippage=0.002),
    "long_static_2x": dict(start="2009-07-01", end="2026-08-07", ttm=False,
                           commission=0.002, slippage=0.002),
    "mid_ttm_0x": dict(start="2020-01-01", end="2026-08-07", ttm=True,
                       commission=0.0, slippage=0.0),
}

REGIMES = [
    ("Long bull (post-GFC)", "2009-07-01", "2020-02-19"),
    ("COVID crash", "2020-02-19", "2020-03-23"),
    ("COVID recovery", "2020-03-23", "2022-01-03"),
    ("2022 bear", "2022-01-03", "2022-10-12"),
    ("Bull 2022-2025", "2022-10-12", "2025-02-19"),
    ("2025 correction", "2025-02-19", "2025-04-08"),
    ("Recovery 2025-2026", "2025-04-08", "2026-08-07"),
]


def spy_curve(start, end):
    prices = pd.read_csv(DATA, index_col=0, parse_dates=True)
    s = prices["SPY"].loc[start:end].dropna()
    return 100000.0 * (1 + s.pct_change().fillna(0)).cumprod()


def window_return(curve, start, end):
    s = curve.loc[start:end]
    if s.empty:
        return None
    return s.iloc[-1] / s.iloc[0] - 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", choices=list(SCENARIOS), required=True)
    parser.add_argument("--cash", type=float, default=100000.0)
    args = parser.parse_args()

    cfg = SCENARIOS[args.scenario]
    values, holdings_log, metrics, strat = ubt.run_backtest(
        start=cfg["start"], end=cfg["end"], cash=args.cash,
        commission=cfg["commission"], slippage=cfg["slippage"],
        ttm_dividends=cfg["ttm"], quiet=True)

    RESULTS.mkdir(exist_ok=True)
    values.to_csv(RESULTS / ("validate_%s.csv" % args.scenario),
                  header=["value"])

    spy = spy_curve(cfg["start"], cfg["end"])
    spy_metrics = compute_metrics(spy)

    print()
    print("=" * 74)
    print("SCENARIO %s  (%s -> %s, cash $%s, sleeve=%s, comm=%.3f slip=%.3f)"
          % (args.scenario, cfg["start"], cfg["end"], format(args.cash, ",.0f"),
             "TTM" if cfg["ttm"] else "static", cfg["commission"],
             cfg["slippage"]))
    print("=" * 74)
    print("  %-22s %12s %12s" % ("", "Ult-Hybrid", "SPY"))
    print("  %-22s %11.1f%% %11.1f%%"
          % ("Total return", metrics["total_return_pct"],
             spy_metrics["total_return_pct"]))
    print("  %-22s %11.1f%% %11.1f%%"
          % ("Annualized", metrics["annualized_return_pct"],
             spy_metrics["annualized_return_pct"]))
    print("  %-22s %11.1f%% %11.1f%%"
          % ("Max drawdown", metrics["max_drawdown_pct"],
             spy_metrics["max_drawdown_pct"]))
    print("  %-22s %11.1f%% %11.1f%%"
          % ("Volatility", metrics["volatility_pct"],
             spy_metrics["volatility_pct"]))
    print("  %-22s %11.2f %11.2f"
          % ("Sharpe", metrics["sharpe_ratio"], spy_metrics["sharpe_ratio"]))

    if args.scenario.startswith("long"):
        print()
        print("Regime analysis (Ult-Hybrid vs SPY, total return in window):")
        print("  %-22s %12s %12s %10s" % ("Regime", "Ult-Hybrid", "SPY", "Edge"))
        for name, s, e in REGIMES:
            r_uh = window_return(values, s, e)
            r_spy = window_return(spy, s, e)
            if r_uh is None or r_spy is None:
                continue
            print("  %-22s %11.1f%% %11.1f%% %9.1f%%"
                  % (name, r_uh * 100, r_spy * 100, (r_uh - r_spy) * 100))

        print()
        print("Yearly returns (Ult-Hybrid vs SPY):")
        uh_y = values.resample("YE").last().pct_change().dropna()
        spy_y = spy.resample("YE").last().pct_change().dropna()
        print("  %-6s %12s %12s" % ("Year", "Ult-Hybrid", "SPY"))
        for y in uh_y.index:
            print("  %-6d %11.1f%% %11.1f%%"
                  % (y.year, uh_y[y] * 100,
                     spy_y[y] * 100 if y in spy_y.index else float("nan")))

        m_uh = values.resample("ME").last().pct_change().dropna()
        m_spy = spy.resample("ME").last().pct_change().dropna()
        comp = pd.DataFrame({"uh": m_uh, "spy": m_spy}).dropna()
        beta = comp["uh"].cov(comp["spy"]) / comp["spy"].var()
        alpha_m = comp["uh"].mean() - beta * comp["spy"].mean()
        print()
        print("Monthly regression vs SPY: beta=%.2f  monthly alpha=%.2f%%  "
              "annualized alpha=%.1f%%"
              % (beta, alpha_m * 100, alpha_m * 12 * 100))

    print()
    print("Wrote %s" % (RESULTS / ("validate_%s.csv" % args.scenario)))


if __name__ == "__main__":
    main()

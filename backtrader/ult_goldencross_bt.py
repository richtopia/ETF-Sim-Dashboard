"""
Ult-GoldenCross strategy - backtrader port of the ETF_Simulator backtest.

Reference: backtest_engine.py -> select_ult_goldencross()
Siblings:  backtrader/ult_hybrid_bt.py (shared sleeve helpers and strategy
           engine, same execution semantics)

Strategy logic (identical to the local engine):
    1. Every month-start, scan the S&P 500 universe.
    2. Golden-cross regime switch: if SPY's 50-day SMA < its 200-day SMA
       (death cross) -> 100% Defensive; otherwise -> 100% Growth.
    3. Growth sleeve    = top-5 by trailing 12-month momentum (skipping the
                          most recent month) + top-5 by market cap,
                          deduplicated by company, equal-weighted.
    4. Defensive sleeve = top-5 by 12-month low volatility + top-5 by
                          trailing 12-month dividend yield, deduplicated by
                          company, equal-weighted.

Semantics (identical to ult_hybrid_bt.py):
    - Signals use daily closes up to and including the rebalance day; orders
      fill at that same day's close (cheat-on-close). Weights are set at the
      close of day D and earn returns from day D+1 onward.
    - Prices are split- and dividend-adjusted (total return basis), so
      dividends are implicitly reinvested (same basis as the local engine).
    - Market cap / dividend yield use the shared static snapshots generated
      by blueshift/generate_snapshots.py (same as the hybrid port).

Run:
    python backtrader/ult_goldencross_bt.py --start 2020-01-01 --end 2026-08-07 --cash 100000

Outputs:
    - printed performance summary (same metric definitions as the local engine)
    - backtrader/results/equity_curve_gc.csv and holdings_log_gc.csv
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backtrader"))

import ult_hybrid_bt as uh  # noqa: E402  (shared sleeves + strategy engine)


# ---------------------------------------------------------------------------
# Regime + targets (mirror backtest_engine.select_ult_goldencross exactly)
# ---------------------------------------------------------------------------

def golden_cross_targets(closes, spy_closes, today):
    """Target weights for the golden-cross regime.

    Returns (weights dict ticker -> fraction, score (0/100 dummy),
    defensive_pct).
    """
    risk_on = True
    if spy_closes is not None and len(spy_closes) >= 200:
        sma_50 = spy_closes.tail(50).mean()
        sma_200 = spy_closes.tail(200).mean()
        risk_on = sma_50 >= sma_200

    g_pct = 1.0 if risk_on else 0.0

    momentum = uh.top_n_by_momentum(closes, uh.TOP_N)
    market_cap = uh.top_n_by_market_cap(closes, uh.TOP_N)
    growth = uh.merge_sleeves(momentum, market_cap)

    low_vol = uh.top_n_by_low_volatility(closes, uh.TOP_N)
    high_div = uh.top_n_by_dividend_yield(closes, uh.TOP_N)
    defensive = uh.merge_sleeves(low_vol, high_div)

    weights = {}
    d_pct = 1.0 - g_pct
    if g_pct > 0 and growth:
        w = g_pct / len(growth)
        for ticker in growth:
            weights[ticker] = weights.get(ticker, 0.0) + w
    if d_pct > 0 and defensive:
        w = d_pct / len(defensive)
        for ticker in defensive:
            weights[ticker] = weights.get(ticker, 0.0) + w

    return weights, (0.0 if risk_on else 100.0), d_pct


class UltGoldenCrossStrategy(uh.UltHybridStrategy):
    """Monthly-rebalanced golden-cross regime switch on the same growth /
    defensive sleeves as Ult-Hybrid."""

    def compute_targets(self, closes, spy_closes, today):
        return golden_cross_targets(closes, spy_closes, today)


def run_backtest(start="2020-01-01", end="2026-08-07", cash=100000.0,
                 data_path=None, commission=0.0, slippage=0.0,
                 ttm_dividends=False, dividends_path=None, quiet=False):
    """Run the Ult-GoldenCross backtrader backtest.

    Returns (equity_curve: pd.Series, holdings_log: list, metrics: dict,
             strategy).
    """
    return uh.run_backtest(
        start=start, end=end, cash=cash, data_path=data_path,
        commission=commission, slippage=slippage,
        ttm_dividends=ttm_dividends, dividends_path=dividends_path,
        quiet=quiet, strategy_cls=UltGoldenCrossStrategy)


def main():
    parser = argparse.ArgumentParser(
        description="Ult-GoldenCross backtrader backtest")
    parser.add_argument("--start", default="2020-01-01")
    parser.add_argument("--end", default="2026-08-07")
    parser.add_argument("--cash", type=float, default=100000.0)
    parser.add_argument("--data", default=None)
    parser.add_argument("--commission", type=float, default=0.0)
    parser.add_argument("--slippage", type=float, default=0.0)
    parser.add_argument("--ttm-dividends", action="store_true")
    parser.add_argument("--dividends", default=None)
    parser.add_argument("--outdir",
                        default=str(ROOT / "backtrader" / "results"))
    args = parser.parse_args()

    values, holdings_log, metrics, strat = run_backtest(
        start=args.start, end=args.end, cash=args.cash, data_path=args.data,
        commission=args.commission, slippage=args.slippage,
        ttm_dividends=args.ttm_dividends, dividends_path=args.dividends)

    print()
    print("=" * 62)
    print("BACKTRADER GOLDEN-CROSS SUMMARY  %s -> %s  (cash $%s)"
          % (args.start, args.end, format(args.cash, ",.0f")))
    print("=" * 62)
    print("  Final value        : $%s" % format(values.iloc[-1], ",.2f"))
    print("  Total return       : %.2f%%" % metrics["total_return_pct"])
    print("  Annualized return  : %.2f%%" % metrics["annualized_return_pct"])
    print("  Max drawdown       : %.2f%%" % metrics["max_drawdown_pct"])
    print("  Volatility         : %.2f%%" % metrics["volatility_pct"])
    print("  Sharpe ratio       : %.2f" % metrics["sharpe_ratio"])
    print("=" * 62)

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    values.to_csv(outdir / "equity_curve_gc.csv", header=["value"])
    import csv as _csv
    with open(outdir / "holdings_log_gc.csv", "w", newline="") as f:
        writer = _csv.writer(f)
        writer.writerow(["date", "score", "defensive_pct", "cash", "value",
                         "holdings"])
        for h in holdings_log:
            writer.writerow([h["date"], h["score"], h["defensive_pct"],
                             h.get("cash", ""), h.get("value", ""),
                             ";".join("%s=%.4f" % (t, w)
                                      for t, w in h["holdings"])])
    print("Wrote %s and %s" % (outdir / "equity_curve_gc.csv",
                               outdir / "holdings_log_gc.csv"))


if __name__ == "__main__":
    main()

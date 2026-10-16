"""
Refresh the live-trading inputs for Ult-Hybrid:

    1. Consolidated Risk Scores   -> dashboard/risk_kpi.json (generate_risk_kpi.py)
    2. Universe / shares / yields -> blueshift/snapshot_data.py (generate_snapshots.py)
    3. Trailing-12m dividends     -> cache/dividends_live.csv (for the TTM sleeve)

Run this monthly, just before the rebalance:
    python live/refresh_data.py

Requires network access (FRED + Yahoo Finance). All steps are idempotent.
"""

import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "blueshift"))

import pandas as pd  # noqa: E402


def refresh_risk_kpi():
    print("=" * 60)
    print("1/3 Consolidated Risk Scores (FRED + Yahoo)")
    print("=" * 60)
    import generate_risk_kpi  # noqa: E402
    generate_risk_kpi.main()


def refresh_snapshots():
    print("=" * 60)
    print("2/3 Universe / shares / yields snapshot (Wikipedia + Yahoo)")
    print("=" * 60)
    sys.path.insert(0, str(ROOT / "blueshift"))
    import generate_snapshots  # noqa: E402
    generate_snapshots.main()


def refresh_dividends():
    print("=" * 60)
    print("3/3 Trailing-12m dividends (Yahoo)")
    print("=" * 60)
    import yfinance as yf

    from snapshot_data import SP500_TICKERS  # noqa: E402

    end = date.today()
    start = end - timedelta(days=400)
    out = ROOT / "cache" / "dividends_live.csv"

    all_divs = {}
    batch_size = 50
    tickers = list(SP500_TICKERS)
    # yfinance batch downloads handle dash-form tickers reliably (BRK-B);
    # map back to the dot form used everywhere else.
    yf_names = {t.replace(".", "-"): t for t in tickers}
    for i in range(0, len(yf_names), batch_size):
        batch = list(yf_names)[i:i + batch_size]
        try:
            data = yf.download(batch, start=start, end=end, actions=True,
                               auto_adjust=False, progress=False, threads=True)
            if data is None or data.empty:
                continue
            if isinstance(data.columns, pd.MultiIndex):
                divs = data["Dividends"]
            else:
                divs = data[["Dividends"]].rename(
                    columns={"Dividends": batch[0]})
            for sym in divs.columns:
                t = yf_names.get(sym, sym)
                s = divs[sym].dropna()
                if len(s):
                    all_divs[t] = s
        except Exception as exc:
            print("  batch %d failed: %s" % (i // batch_size + 1, exc))

    if not all_divs:
        print("ERROR: no dividend data fetched")
        sys.exit(1)
    matrix = pd.DataFrame(all_divs).sort_index().fillna(0.0)
    matrix.to_csv(out)
    print("wrote %s: %d tickers, %d rows (%s -> %s)"
          % (out, len(matrix.columns), len(matrix),
             matrix.index[0].date(), matrix.index[-1].date()))


if __name__ == "__main__":
    refresh_risk_kpi()
    refresh_snapshots()
    refresh_dividends()
    print("=" * 60)
    print("All inputs refreshed. Now run: python live/alpaca_paper.py")
    print("=" * 60)

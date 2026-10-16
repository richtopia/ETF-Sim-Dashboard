"""Fetch the S&P 500 universe + SPY daily data from Stooq (free, keyless)
and cache a wide closes matrix for vendor-independence checking.

Stooq prices are split-adjusted but NOT dividend-adjusted (price-return
basis). Run: python backtrader/fetch_stooq.py
"""

import sys
import time
from pathlib import Path

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "blueshift"))

from snapshot_data import SP500_TICKERS  # noqa: E402

OUT = ROOT / "cache" / "stooq_prices.csv"
START = "2008-06-01"


def fetch(ticker):
    sym = ticker.lower() + ".us"
    url = "https://stooq.com/q/d/l/"
    params = {"s": sym, "i": "d", "d1": START}
    r = requests.get(url, params=params, timeout=30)
    if r.status_code != 200 or "Date" not in r.text[:200]:
        return None
    df = pd.read_csv(pd.io.common.StringIO(r.text))
    df["Date"] = pd.to_datetime(df["Date"])
    return df.set_index("Date")["Close"]


def main():
    prices = pd.read_csv(ROOT / "cache" /
                         "prices_e958659260f689ee3fc54788815cddbe.csv",
                         index_col=0, parse_dates=True)
    universe = [t for t in SP500_TICKERS if t in prices.columns]
    print("fetching %d tickers from Stooq..." % len(universe))

    series = {}
    for i, t in enumerate(universe):
        try:
            s = fetch(t)
            if s is not None and len(s):
                idx = pd.to_datetime(s.index, errors="coerce")
                if idx.isna().any():
                    continue
                s.index = idx
                series[t] = s
        except Exception as e:
            print("  %s failed: %s" % (t, e))
        if i % 50 == 0:
            print("  %d/%d..." % (i, len(universe)))
        time.sleep(0.15)

    spy = fetch("SPY")
    if spy is not None:
        idx = pd.to_datetime(spy.index, errors="coerce")
        spy.index = idx
        series["SPY"] = spy

    matrix = pd.DataFrame(series).sort_index()
    matrix.index = pd.to_datetime(matrix.index, errors="coerce")
    matrix = matrix.loc[matrix.index.notna()]
    matrix = matrix.loc[matrix.index >= pd.Timestamp(START)]
    matrix.to_csv(OUT)
    print("wrote %s: %d tickers, %d rows, %s -> %s"
          % (OUT, len(matrix.columns), len(matrix),
             matrix.index[0].date(), matrix.index[-1].date()))
    print("rows with data per ticker (sample):")
    print(matrix.notna().sum().nlargest(5).to_string())
    print("tickers with no data at all:", list(matrix.columns[matrix.isna().all()])[:10])


if __name__ == "__main__":
    main()

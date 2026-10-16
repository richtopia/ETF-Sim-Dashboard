"""Dump actual vs expected portfolios and analyze what lookback the actual picks imply."""
import csv
import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "blueshift"))

import _mock_blueshift  # noqa: E402
_mock_blueshift.install_mock()

RUN = Path(r"C:\Users\rich\Downloads\7269c7aa-9857-4aef-a832-c53984bc552d")

prices = pd.read_csv(ROOT / "cache" / "prices_e958659260f689ee3fc54788815cddbe.csv",
                     index_col=0, parse_dates=True).loc[: "2026-08-07"]
spy = prices["SPY"]

spec = importlib.util.spec_from_file_location("uh", ROOT / "blueshift" / "ult_hybrid.py")
uh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(uh)
sp500 = [t for t in uh.SP500_TICKERS if t in prices.columns]
universe = prices[sp500]

pos = pd.read_csv(RUN / "performance" / "positions.csv")
pos["date"] = pd.to_datetime(pos["date"], utc=True, errors="coerce")
pos = pos.dropna(subset=["date"]).set_index("date")


def actual_for(ym):
    y, m = ym
    ts = pos.index[pos.index.month == m][pos.index[pos.index.month == m].year == y]
    if len(ts) == 0:
        return None
    row = pos.loc[ts[0]]
    return {c.split(":")[1].split("[")[0]: float(v)
            for c, v in row.items() if pd.notna(v) and float(v) > 0}


def momentum_rank(date, lookback, skip):
    prev = universe.loc[:date].iloc[:-1]
    s, e = prev.iloc[-lookback], prev.iloc[-skip]
    v = (s > 0) & (e > 0)
    m = (e[v] / s[v] - 1.0).dropna().sort_values(ascending=False)
    return m


for ym in [(2022, 3), (2024, 5), (2025, 8), (2025, 12)]:
    act = actual_for(ym)
    if not act:
        continue
    print("=" * 100)
    print(ym, "ACTUAL portfolio:", sorted(act))
    # momentum ranks of actual names under 252/21 and 365/30 windows
    d = pd.Timestamp(f"{ym[0]:04d}-{ym[1]:02d}-01")
    d = prices.index[prices.index.get_indexer([d], method="ffill")[0]]
    for lookback, skip, label in [(252, 21, "12m(252td/21)"), (365, 30, "12m(365cal/30)"), (180, 15, "8.5m(180td/15)"), (126, 10, "6m(126td/10)")]:
        if len(prices.loc[:d]) < lookback + 30:
            continue
        mom = momentum_rank(d, lookback, skip)
        ranks = {t: i + 1 for i, t in enumerate(mom.index)}
        actual_ranks = sorted((ranks.get(t, 999), t) for t in act)
        top5 = list(mom.index[:5])
        print(f"  {label}: top5={top5} | actual-name ranks={actual_ranks[:8]}")

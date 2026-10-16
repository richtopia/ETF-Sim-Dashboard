"""Cross-check the dividend/split adjustment math of the cached price matrix.

Reconstruct total-return (dividend-reinvested) prices from RAW (split-only
adjusted) closes + per-share dividends, and compare against the yfinance
auto_adjust=True cache used by all the engines.

Run: python backtrader/_check_adjustments.py
"""

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent

raw_all = pd.read_csv(ROOT / "cache" / "ohlc_2020_2026.csv",
                      index_col=0, parse_dates=True, header=[0, 1])
divs = pd.read_csv(ROOT / "cache" / "dividends_e958659260f689ee3fc54788815cddbe.csv",
                   index_col=0, parse_dates=True)
adj = pd.read_csv(ROOT / "cache" / "prices_e958659260f689ee3fc54788815cddbe.csv",
                  index_col=0, parse_dates=True)

raw = raw_all["Close"]

names = [c for c in raw.columns if c in adj.columns]
print("checking %d names (2020-06 -> 2026-08)..." % len(names))

worst = []
for t in names:
    r = raw[t].dropna()
    d = divs[t].reindex(r.index).fillna(0.0)
    # reinvested total-return index: tr(t) = tr(t-1) * raw(t)/raw(t-1) * (1 + div(t)/raw(t-1))
    tr = (r / r.shift(1)).fillna(1.0) * (1.0 + d / r.shift(1)).fillna(1.0)
    tr = 100.0 * tr.cumprod()
    a = adj[t].reindex(tr.index)
    a = 100.0 * a / a.iloc[0]
    both = pd.concat([tr, a], axis=1).dropna()
    both.columns = ["reconstructed", "cache"]
    if len(both) < 100:
        continue
    rel = ((both["reconstructed"] / both["cache"]) - 1.0).abs()
    worst.append((rel.max(), t))

worst.sort(reverse=True)
print("largest max-relative-deviations (reconstructed vs cache):")
for dev, t in worst[:8]:
    print("  %-6s max deviation: %.4f%%" % (t, dev * 100))
median = sorted(worst)[len(worst) // 2][0]
print("median max deviation: %.4f%%" % (median * 100))

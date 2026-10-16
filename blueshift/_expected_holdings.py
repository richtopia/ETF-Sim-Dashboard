"""Expected Ult-Hybrid holdings for the Blueshift run (2020-01-01 -> 2026-08-07).

Run: python blueshift/_expected_holdings.py
"""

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

import backtest_engine as be  # noqa: E402

prices = pd.read_csv(ROOT / "cache" / "prices_e958659260f689ee3fc54788815cddbe.csv",
                     index_col=0, parse_dates=True).loc[: "2026-08-07"]

spec = importlib.util.spec_from_file_location("uh", ROOT / "blueshift" / "ult_hybrid.py")
uh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(uh)

sp500 = [t for t in uh.SP500_TICKERS if t in prices.columns]
spy = prices["SPY"]
universe = prices[sp500]
rebal = [d for d in be.get_rebalance_dates(prices.index, "monthly")
         if pd.Timestamp("2020-01-01") <= d <= pd.Timestamp("2026-08-07")]


def port_signal(date):
    prev = universe.loc[:date].iloc[:-1]
    if len(prev) == 0:
        return {}
    spy_prev = spy.loc[:date].iloc[:-1]
    below_sma = len(spy_prev) >= 200 and spy_prev.iloc[-1] < spy_prev.tail(200).mean()
    today = date.strftime("%Y%m%d")
    best = None
    for key in uh.RISK_SCORES:
        if key <= today and (best is None or key > best):
            best = key
    score = uh.RISK_SCORES.get(best, 0.0)
    def_pct = 1.0 if below_sma else (0.0 if score < 40 else (0.5 if score <= 60 else 1.0))
    if len(prev) >= 252:
        s, e = prev.iloc[-252], prev.iloc[-21]
        v = (s > 0) & (e > 0)
        mom = list(((e[v] / s[v] - 1.0).dropna().sort_values(ascending=False).index[:5]))
    else:
        mom = []
    latest = prev.iloc[-1]
    caps = {}
    for t in sp500:
        px = latest.get(t, np.nan)
        sh = uh.SHARES_OUTSTANDING.get(t)
        if pd.notna(px) and px > 0 and sh:
            caps[t] = px * float(sh)
    alt = {a: p for p, al in uh.COMPANY_GROUPS.items() for a in al}
    merged = {}
    for t, c in caps.items():
        merged[alt.get(t, t)] = merged.get(alt.get(t, t), 0.0) + c
    mc = sorted(merged, key=lambda t: merged[t], reverse=True)[:5]
    if len(prev) >= 252:
        vol = list(prev.tail(252).pct_change(fill_method=None).std().dropna()
                   .sort_values().index[:5])
    else:
        vol = []
    valid = latest[latest > 0]
    div = sorted(valid.index, key=lambda t: uh.DIVIDEND_YIELD.get(t, 0.0), reverse=True)[:5]

    def merge(a, b):
        out, seen = [], set()
        for t in list(a) + list(b):
            base = uh.BASE_COMPANY.get(t, t)
            if base not in seen:
                out.append(t)
                seen.add(base)
        return out

    g = merge(mom, mc)
    d = merge(vol, div)
    w = {}
    if (1.0 - def_pct) > 0 and g:
        for t in g:
            w[t] = w.get(t, 0.0) + (1.0 - def_pct) / len(g)
    if def_pct > 0 and d:
        for t in d:
            w[t] = w.get(t, 0.0) + def_pct / len(d)
    return w, score, def_pct


lines = []
for d in rebal:
    w, score, def_pct = port_signal(d)
    holdings = ", ".join(f"{t} {wd*100:.1f}%" for t, wd in sorted(w.items()))
    lines.append(f"{d.strftime('%Y-%m-%d')} | score={score:5.1f} def={def_pct:.0%} | {holdings}")

out = ROOT / "blueshift" / "expected_holdings.txt"
Path(out).write_text("\n".join(lines), encoding="utf-8")
print(f"wrote {out} ({len(lines)} rebalances)")

for d in ["2020-06-30", "2020-12-31", "2021-12-31", "2022-12-31",
          "2023-12-31", "2024-12-31", "2025-12-31"]:
    month = d[:7]
    best = max((x for x in rebal if x.strftime("%Y-%m") == month), default=None)
    if best is None:
        continue
    line = next(l for l in lines if l.startswith(best.strftime("%Y-%m-%d")))
    print("\n" + line)

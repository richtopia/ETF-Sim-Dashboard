"""Test hypothesis: Blueshift '1d' bars are CALENDAR days (LOCF-imputed).

If true, a request for 252 '1d' bars spans ~8.3 calendar months, so the
momentum/vol lookbacks are ~8.3 months instead of 12, changing selections.

We resample yfinance daily data to calendar days (ffill) and re-run the
signal logic, then compare holdings with the ACTUAL Blueshift run.
"""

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

import backtest_engine as be  # noqa: E402

RUN = Path(r"C:\Users\rich\Downloads\7269c7aa-9857-4aef-a832-c53984bc552d")

prices = pd.read_csv(ROOT / "cache" / "prices_e958659260f689ee3fc54788815cddbe.csv",
                     index_col=0, parse_dates=True).loc[: "2026-08-07"]
spy = prices["SPY"]

spec = importlib.util.spec_from_file_location("uh", ROOT / "blueshift" / "ult_hybrid.py")
uh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(uh)
sp500 = [t for t in uh.SP500_TICKERS if t in prices.columns]
universe = prices[sp500]

# calendar-day series with LOCF (weekends/holidays carried forward)
cal = universe.resample("D").ffill()
spy_cal = spy.resample("D").ffill()

# actual month-end holdings from the run
pos = pd.read_csv(RUN / "performance" / "positions.csv")
pos["date"] = pd.to_datetime(pos["date"], utc=True, errors="coerce")
pos = pos.dropna(subset=["date"]).set_index("date")


def actual_holdings():
    out = {}
    for ts, row in pos.iterrows():
        key = (ts.year, ts.month)
        if key not in out:
            out[key] = {c.split(":")[1].split("[")[0]: float(v)
                        for c, v in row.items()
                        if pd.notna(v) and float(v) > 0}
    return out


actual = actual_holdings()


def signal(date, cal_prices, cal_spy, use_calendar_bars):
    """Signal computed on calendar-day bars: iloc[-252] etc. now span
    calendar days. LOOKBACK/SKIP adjusted to keep ~12m/~1m intent."""
    if use_calendar_bars:
        prev = cal_prices.loc[:date].iloc[:-1]
        # 12 months ~ 365 calendar bars; skip 1 month ~ 30 calendar bars
        lookback, skip = 365, 30
    else:
        prev = universe.loc[:date].iloc[:-1]
        lookback, skip = 252, 21
    if len(prev) < lookback:
        return {}
    spy_prev = cal_spy.loc[:date].iloc[:-1] if use_calendar_bars else spy.loc[:date].iloc[:-1]
    sma = spy_prev.tail(280).mean() if use_calendar_bars else spy_prev.tail(200).mean()
    below_sma = len(spy_prev) >= 280 and spy_prev.iloc[-1] < sma
    today = date.strftime("%Y%m%d")
    best = None
    for key in uh.RISK_SCORES:
        if key <= today and (best is None or key > best):
            best = key
    score = uh.RISK_SCORES.get(best, 0.0)
    def_pct = 1.0 if below_sma else (0.0 if score < 40 else (0.5 if score <= 60 else 1.0))
    s, e = prev.iloc[-lookback], prev.iloc[-skip]
    v = (s > 0) & (e > 0)
    mom = list(((e[v] / s[v] - 1.0).dropna().sort_values(ascending=False).index[:5]))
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
    if use_calendar_bars:
        # volatility over ~12 months of real trading days: drop flat days
        rets = prev.tail(lookback).pct_change(fill_method=None)
        vol = rets.std().dropna().sort_values()
        vol = list(vol.index[:5])
    else:
        vol = list(prev.tail(lookback).pct_change(fill_method=None).std().dropna()
                   .sort_values().index[:5])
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

    return set(merge(mom, mc)) | set(merge(vol, div))


tests = [(2020, 3), (2022, 3), (2022, 7), (2023, 6), (2024, 5), (2025, 3),
         (2025, 8), (2025, 12), (2026, 3), (2026, 7)]

for (y, m) in tests:
    d = pd.Timestamp(f"{y:04d}-{m:02d}-01")
    d = cal.index[cal.index.get_indexer([d], method="ffill")[0]]
    act = set(actual.get((y, m), {}))
    for label, fn in [("trading-bars(252/21) ", lambda: signal(d, cal, spy_cal, False)),
                      ("calendar-bars(365/30)", lambda: signal(d, cal, spy_cal, True))]:
        pred = fn()
        common = act & pred
        jac = len(common) / max(1, len(act | pred))
        print(f"{y:04d}-{m:02d} {label}  match={len(common)}/{len(act)}  jaccard={jac:.2f}")

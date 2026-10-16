"""Compare the local ETF_Simulator Ult-Hybrid engine vs the Blueshift port.

Run: python blueshift/_compare_engines.py
"""

import hashlib
import importlib.util
import json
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

START = "2020-01-01"
END = "2026-08-07"

# --- Load cached S&P 500 prices (the big 589-col cache) ----------------------
PRICES_FILE = ROOT / "cache" / "prices_e958659260f689ee3fc54788815cddbe.csv"
DIV_FILE = ROOT / "cache" / "dividends_e958659260f689ee3fc54788815cddbe.csv"
prices = pd.read_csv(PRICES_FILE, index_col=0, parse_dates=True)
dividends = pd.read_csv(DIV_FILE, index_col=0, parse_dates=True)
prices = prices.loc[:"2026-08-07"]
dividends = dividends.reindex(columns=prices.columns).fillna(0.0)
print("price data:", prices.index[0].date(), "->", prices.index[-1].date(),
      "| days:", len(prices), "| cols:", len(prices.columns))

# S&P 500 list as embedded in the Blueshift port
spec = importlib.util.spec_from_file_location("ult_hybrid", ROOT / "blueshift" / "ult_hybrid.py")
uh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(uh)

sp500 = [t for t in uh.SP500_TICKERS if t in prices.columns]
spy = prices["SPY"]
universe_prices = prices[sp500]
universe_divs = dividends[sp500]
print("universe:", len(sp500), "tickers")

shares = {}
with open(ROOT / "cache" / "shares_outstanding.json") as f:
    raw = json.load(f)
for t in sp500:
    if t in raw and raw[t]:
        shares[t] = float(raw[t])

# --- Risk scores --------------------------------------------------------------
with open(ROOT / "dashboard" / "risk_kpi.json") as f:
    kpi = json.load(f)
kpi_dates = pd.to_datetime(kpi["dates"])
kpi_scores = pd.Series(kpi["composite"], index=kpi_dates)

# sanity check embedded scores vs the source file
mismatch = []
for key, val in uh.RISK_SCORES.items():
    ts = pd.Timestamp(f"{key[:4]}-{key[4:6]}-{key[6:8]}")
    src = kpi_scores.loc[:ts].iloc[-1]
    if abs(src - val) > 0.5:
        mismatch.append((key, val, src))
print("embedded risk-score mismatches vs source (>0.5):", len(mismatch))

# --- Rebalance dates ----------------------------------------------------------
rebal = be.get_rebalance_dates(prices.index, "monthly")
rebal = [d for d in rebal if pd.Timestamp(START) <= d <= pd.Timestamp(END)]
print("rebalance dates:", len(rebal))


# --- Local engine simulation (as the dashboard does) --------------------------
def run_local(price_df, div_df, shares_dict, benchmark, scores):
    vals, log = be.simulate_portfolio(
        prices=price_df,
        shares=shares_dict,
        rebalance_dates=rebal,
        selection_rule="ult_hybrid",
        n=10,
        weighting="equal",
        starting_value=10000.0,
        dividends=div_df,
        benchmark_prices=benchmark,
        risk_kpi_scores=scores,
    )
    return vals.loc[START:END].dropna(), log


local_vals, local_log = run_local(universe_prices, universe_divs, shares, spy, kpi_scores)
local_ret = (local_vals.iloc[-1] / local_vals.iloc[0]) - 1


# --- Blueshift-port logic on the same data ------------------------------------
def port_signal(date):
    """Compute Ult-Hybrid weights exactly like blueshift/ult_hybrid.py,
    using data only up to the previous close (as at month-start open)."""
    prev = universe_prices.loc[:date]
    prev = prev.iloc[:-1] if len(prev) > 1 else prev
    if len(prev) == 0:
        return {}
    # 1. SMA brake (SPY through previous close)
    spy_prev = spy.loc[:date].iloc[:-1]
    below_sma = len(spy_prev) >= 200 and spy_prev.iloc[-1] < spy_prev.tail(200).mean()
    # 2. Risk score (embedded month-start values, latest <= date)
    today = date.strftime("%Y%m%d")
    best = None
    for key in uh.RISK_SCORES:
        if key <= today and (best is None or key > best):
            best = key
    score = uh.RISK_SCORES.get(best, 0.0)
    # 3. allocation
    if below_sma:
        def_pct = 1.0
    elif score < 40.0:
        def_pct = 0.0
    elif score <= 60.0:
        def_pct = 0.5
    else:
        def_pct = 1.0
    # 4. growth sleeve
    if len(prev) >= 252:
        s, e = prev.iloc[-252], prev.iloc[-21]
        valid = (s > 0) & (e > 0)
        mom = (e[valid] / s[valid] - 1.0).dropna().sort_values(ascending=False)
        mom_list = list(mom.index[:5])
    else:
        mom_list = []
    latest = prev.iloc[-1]
    caps = {}
    for t in sp500:
        px = latest.get(t, np.nan)
        sh = uh.SHARES_OUTSTANDING.get(t)
        if pd.notna(px) and px > 0 and sh:
            caps[t] = px * float(sh)
    alt_to_primary = {a: p for p, alts in uh.COMPANY_GROUPS.items() for a in alts}
    merged_caps = {}
    for t, c in caps.items():
        primary = alt_to_primary.get(t, t)
        merged_caps[primary] = merged_caps.get(primary, 0.0) + c
    mc_list = sorted(merged_caps, key=lambda t: merged_caps[t], reverse=True)[:5]
    # 5. defensive sleeve
    if len(prev) >= 252:
        vol = prev.tail(252).pct_change(fill_method=None).std().dropna().sort_values()
        vol_list = list(vol.index[:5])
    else:
        vol_list = []
    valid_px = latest[latest > 0]
    div_list = sorted(valid_px.index,
                      key=lambda t: uh.DIVIDEND_YIELD.get(t, 0.0), reverse=True)[:5]
    # 6. merge + weights
    def merge_sleeves(a, b):
        out, seen = [], set()
        for t in list(a) + list(b):
            base = uh.BASE_COMPANY.get(t, t)
            if base not in seen:
                out.append(t)
                seen.add(base)
        return out
    growth = merge_sleeves(mom_list, mc_list)
    defensive = merge_sleeves(vol_list, div_list)
    w = {}
    if (1.0 - def_pct) > 0 and growth:
        gw = (1.0 - def_pct) / len(growth)
        for t in growth:
            w[t] = w.get(t, 0.0) + gw
    if def_pct > 0 and defensive:
        dw = def_pct / len(defensive)
        for t in defensive:
            w[t] = w.get(t, 0.0) + dw
    return w, score, def_pct, mom_list, mc_list, vol_list, div_list


# Simulate the port with the same no-cost close-to-close mechanics
daily_returns = universe_prices.pct_change().fillna(0.0)
port_vals = pd.Series(index=prices.index, dtype=float)
current_w = {}
current_tickers = []
value = 10000.0
port_log = []
for date in prices.index:
    if date in rebal:
        w, score, def_pct, mom, mc, vol, div = port_signal(date)
        if w:
            current_w, current_tickers = w, list(w.keys())
        port_log.append({"date": date.strftime("%Y-%m-%d"),
                         "score": score, "def": def_pct,
                         "mom": mom, "mc": mc, "vol": vol, "div": div,
                         "weights": {k: round(v, 4) for k, v in sorted(w.items())}})
    if not current_tickers:
        port_vals.iloc[port_vals.index.get_loc(date)] = value
        continue
    if date in rebal:
        port_vals.iloc[port_vals.index.get_loc(date)] = value
    else:
        ret = 0.0
        for t in current_tickers:
            if t in daily_returns.columns:
                r = daily_returns.loc[date, t]
                if pd.notna(r):
                    ret += current_w.get(t, 0.0) * r
        value *= (1 + ret)
        port_vals.iloc[port_vals.index.get_loc(date)] = value

port_vals = port_vals.loc[START:END].dropna()
port_ret = (port_vals.iloc[-1] / port_vals.iloc[0]) - 1

print(f"\nLOCAL engine  : {local_ret*100:.1f}%   final value {local_vals.iloc[-1]:,.0f}")
print(f"BLUESHIFT logic (no costs): {port_ret*100:.1f}%   final value {port_vals.iloc[-1]:,.0f}")

# --- month-by-month holdings diff ---------------------------------------------
local_by_date = {h["date"]: h["holdings"] for h in local_log}
diff_months = 0
for entry in port_log:
    d = entry["date"]
    lh = {h["ticker"] for h in local_by_date.get(d, []) if h["weight"] > 0}
    ph = {t for t, w in entry["weights"].items() if w > 0}
    if lh != ph:
        diff_months += 1
        if diff_months <= 12:
            print(f"\n--- {d}  (local vs blueshift-logic) ---")
            print("  local only  :", sorted(lh - ph)[:12])
            print("  port only   :", sorted(ph - lh)[:12])
print(f"\nmonths with different holdings: {diff_months}/{len(port_log)}")

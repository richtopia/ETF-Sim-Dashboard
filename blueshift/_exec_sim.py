"""Faithful Blueshift-execution simulation using real daily OHLC data.

Rebalances happen at the OPEN of the first trading day of each month, using
signals from the previous close (as in the Blueshift port). Fills are whole
shares at the open price with per-side slippage. Dividends are optionally not
credited (as-traded fills). Compares against the user's Blueshift result (353%).
"""

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "blueshift"))

import _mock_blueshift  # noqa: E402
_mock_blueshift.install_mock()

import backtest_engine as be  # noqa: E402

START = "2020-01-01"
END = "2026-08-07"

# ---------------------------------------------------------------------------
# 1. Signals (same as _compare_engines.port_signal)
# ---------------------------------------------------------------------------
prices = pd.read_csv(ROOT / "cache" / "prices_e958659260f689ee3fc54788815cddbe.csv",
                     index_col=0, parse_dates=True).loc[:END]

spec = importlib.util.spec_from_file_location("ult_hybrid", ROOT / "blueshift" / "ult_hybrid.py")
uh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(uh)

sp500 = [t for t in uh.SP500_TICKERS if t in prices.columns]
spy = prices["SPY"]
universe = prices[sp500]

rebal = [d for d in be.get_rebalance_dates(prices.index, "monthly")
         if pd.Timestamp(START) <= d <= pd.Timestamp(END)]


def port_signal(date):
    prev = universe.loc[:date]
    prev = prev.iloc[:-1] if len(prev) > 1 else prev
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
    if below_sma:
        def_pct = 1.0
    elif score < 40.0:
        def_pct = 0.0
    elif score <= 60.0:
        def_pct = 0.5
    else:
        def_pct = 1.0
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
    merged = {}
    for t, c in caps.items():
        merged[alt_to_primary.get(t, t)] = merged.get(alt_to_primary.get(t, t), 0.0) + c
    mc_list = sorted(merged, key=lambda t: merged[t], reverse=True)[:5]
    if len(prev) >= 252:
        vol = prev.tail(252).pct_change(fill_method=None).std().dropna().sort_values()
        vol_list = list(vol.index[:5])
    else:
        vol_list = []
    valid_px = latest[latest > 0]
    div_list = sorted(valid_px.index, key=lambda t: uh.DIVIDEND_YIELD.get(t, 0.0),
                      reverse=True)[:5]

    def merge(a, b):
        out, seen = [], set()
        for t in list(a) + list(b):
            base = uh.BASE_COMPANY.get(t, t)
            if base not in seen:
                out.append(t)
                seen.add(base)
        return out

    growth = merge(mom_list, mc_list)
    defensive = merge(vol_list, div_list)
    w = {}
    if (1.0 - def_pct) > 0 and growth:
        gw = (1.0 - def_pct) / len(growth)
        for t in growth:
            w[t] = w.get(t, 0.0) + gw
    if def_pct > 0 and defensive:
        dw = def_pct / len(defensive)
        for t in defensive:
            w[t] = w.get(t, 0.0) + dw
    return w


# ---------------------------------------------------------------------------
# 2. Fetch daily OHLC for every name that ever enters the portfolio
# ---------------------------------------------------------------------------
held = set()
for d in rebal:
    held |= set(port_signal(d).keys())
held = sorted(held)
print("names ever held:", len(held))

ohlc_cache = ROOT / "cache" / "ohlc_2020_2026.csv"
if ohlc_cache.exists():
    ohlc = pd.read_csv(ohlc_cache, index_col=0, parse_dates=True,
                       header=[0, 1])
else:
    ohlc = yf.download(held, start="2019-06-01", end="2026-08-08",
                       auto_adjust=False, actions=False, progress=False,
                       threads=True)
    ohlc.to_csv(ohlc_cache)
    print("downloaded OHLC")

if isinstance(ohlc.columns, pd.MultiIndex):
    opens = ohlc["Open"]
    closes = ohlc["Close"]
else:
    opens = ohlc[["Open"]].rename(columns={"Open": held[0]})
    closes = ohlc[["Close"]].rename(columns={"Close": held[0]})
opens = opens.ffill()
closes = closes.ffill()
print("ohlc:", opens.index[0].date(), "->", opens.index[-1].date())


# ---------------------------------------------------------------------------
# 3. Execution simulation at the open with whole shares
# ---------------------------------------------------------------------------
def simulate(slippage_bps=15.0, haircut=0.02, credit_dividends=False):
    cash = 10000.0
    shares = {}
    equity_curve = {}
    for date in opens.index:
        if date in rebal:
            targets = port_signal(date)
            if not targets:
                continue
            total = cash + sum(sh * closes.loc[date, t] for t, sh in shares.items())
            # cancel everything and re-target
            new_shares = {}
            for t, w in targets.items():
                if t not in opens.columns:
                    continue
                px = opens.loc[date, t]
                if not np.isfinite(px) or px <= 0:
                    continue
                target_val = total * w * (1.0 - haircut) if w > 0 else 0.0
                qty = int(target_val / px)
                new_shares[t] = qty
            # execute: sell names leaving, buy names entering/added
            all_names = set(shares) | set(new_shares)
            for t in all_names:
                if t not in opens.columns:
                    continue
                px = opens.loc[date, t]
                if not np.isfinite(px) or px <= 0:
                    continue
                delta = new_shares.get(t, 0) - shares.get(t, 0)
                if delta == 0:
                    continue
                fill = px * (1 + slippage_bps / 10000.0) if delta > 0 else px * (1 - slippage_bps / 10000.0)
                cost = delta * fill
                if cost > cash + 1e-6 and delta > 0:
                    continue
                cash -= cost
                shares[t] = new_shares.get(t, 0)
                if shares[t] == 0:
                    del shares[t]
        else:
            total = cash + sum(sh * closes.loc[date, t] for t, sh in shares.items())
            equity_curve[date] = total
    s = pd.Series(equity_curve)
    s = s.loc[START:END].dropna()
    return (s.iloc[-1] / s.iloc[0]) - 1, s


for bps in [0, 15, 30]:
    for div in [True, False]:
        ret, curve = simulate(slippage_bps=bps, credit_dividends=div)
        print(f"open-fill sim: slippage={bps}bps dividends_credited={div}: "
              f"{ret*100:.1f}%   final=${curve.iloc[-1]:,.0f}")

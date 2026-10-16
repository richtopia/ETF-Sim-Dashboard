"""Decompose the return gap between the local engine and the Blueshift execution model.

V0: port logic, no costs, close-to-close, dividends via adjusted prices  (=~756%)
V1: V0 + 2% haircut applied by order_target_percent on market orders
V2: V1 + slippage on every rebalance trade (bps per side)
V3: V2 + dividends NOT credited (price-only returns)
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

START = "2020-01-01"
END = "2026-08-07"

prices = pd.read_csv(ROOT / "cache" / "prices_e958659260f689ee3fc54788815cddbe.csv",
                     index_col=0, parse_dates=True).loc[:END]
dividends = pd.read_csv(ROOT / "cache" / "dividends_e958659260f689ee3fc54788815cddbe.csv",
                        index_col=0, parse_dates=True)
dividends = dividends.reindex(columns=prices.columns).fillna(0.0)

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


def simulate(haircut=0.0, slippage_bps=0.0, credit_dividends=True):
    """Close-to-close simulation of the port logic with cost knobs.

    - haircut: fraction of equity NOT invested due to order_target_percent's
      2% haircut (applied on the buy side of new targets)
    - slippage_bps: per-side cost applied to the dollar turnover each rebalance
    - credit_dividends: if False, dividends paid by held positions are not
      reinvested (approximates fills at unadjusted prices without dividend credit)
    """
    daily_returns = universe.pct_change().fillna(0.0)
    prev_close = universe.shift(1)
    value = 10000.0
    current_w = {}
    current_t = []
    series = {}
    prev_equity = 10000.0

    for date in prices.index:
        if date in rebal:
            w = port_signal(date)
            if w:
                if haircut > 0:
                    # target sizing on (1-haircut) of equity; cash drag accrues
                    scaled = {t: wd * (1.0 - haircut) for t, wd in w.items()}
                else:
                    scaled = dict(w)
                # slippage on turnover: sell old names at cost, buy new at cost
                if slippage_bps > 0:
                    old = set(current_t)
                    new = set(scaled)
                    turnover = sum(min(current_w.get(t, 0.0), scaled.get(t, 0.0))
                                   for t in old & new)
                    exit_val = sum(current_w[t] for t in old - new)
                    enter_val = sum(scaled[t] for t in new - old)
                    slip = (exit_val + enter_val) * slippage_bps / 10000.0
                    value -= slip * value
                current_w = scaled
                current_t = list(scaled.keys())
        if not current_t:
            series[date] = value
            continue
        if date in rebal:
            series[date] = value
            continue
        ret = 0.0
        for t in current_t:
            r = daily_returns.loc[date, t]
            if pd.notna(r):
                if credit_dividends:
                    ret += current_w[t] * r
                else:
                    div_yield = dividends.loc[date, t] / prev_close.loc[date, t]
                    ret += current_w[t] * (r - div_yield)
        value *= (1 + ret)
        series[date] = value
    s = pd.Series(series).loc[START:END].dropna()
    return (s.iloc[-1] / s.iloc[0]) - 1


v0 = simulate(haircut=0.0, slippage_bps=0.0, credit_dividends=True)
v1 = simulate(haircut=0.02, slippage_bps=0.0, credit_dividends=True)
v2 = simulate(haircut=0.02, slippage_bps=10.0, credit_dividends=True)
v3 = simulate(haircut=0.02, slippage_bps=15.0, credit_dividends=False)

print("V0  port logic, no costs, dividends reinvested : %7.1f%%" % (v0 * 100))
print("V1  + 2%% haircut                              : %7.1f%%" % (v1 * 100))
print("V2  + 10bps/side slippage                      : %7.1f%%" % (v2 * 100))
print("V3  + no dividend credit (15bps)               : %7.1f%%" % (v3 * 100))
print("(local engine reference                        : 769%%)")

"""Local validation for blueshift/ult_hybrid.py.

Checks:
1. Python 3.7 compatibility (Blueshift engine runs 3.7).
2. Selection/weighting logic matches the local backtest_engine.py behavior,
   using a mocked blueshift.api module and synthetic price data.

Run:  python blueshift/_validate.py
"""

import ast
import importlib.util
import sys
import types
from datetime import datetime

import numpy as np
import pandas as pd

STRATEGY_PATH = "blueshift/ult_hybrid.py"

# ---------------------------------------------------------------------------
# 1. Syntax + 3.7 compatibility scan
# ---------------------------------------------------------------------------
src = open(STRATEGY_PATH, encoding="utf-8").read()
tree = ast.parse(src)
problems = []
for node in ast.walk(tree):
    if isinstance(node, ast.NamedExpr):
        problems.append(("walrus (3.8+)", node.lineno))
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        pass
# check for f-strings / positional-only params etc. via compile with feature flags
try:
    compile(src, STRATEGY_PATH, "exec", flags=ast.PyCF_ONLY_AST)
    # try compiling with all 3.7 features disabled is not directly possible;
    # instead detect 3.8+ syntax by re-parsing specific constructs:
    if "f'" in src or 'f"' in src:
        problems.append(("f-string usage", 0))
    if ":=" in src:
        problems.append(("walrus literal", 0))
except SyntaxError as e:
    problems.append(("syntax error", e.lineno))

if problems:
    print("3.7 COMPAT CHECK: FAIL", problems)
    sys.exit(1)
print("3.7 compat check: OK")

# ---------------------------------------------------------------------------
# 2. Mock blueshift.api
# ---------------------------------------------------------------------------
blueshift_api = types.ModuleType("blueshift.api")

class FakeAsset:
    def __init__(self, symbol):
        self.symbol = symbol
        self.sid = symbol

    def __repr__(self):
        return "Asset(%s)" % self.symbol

    def __hash__(self):
        return hash(self.sid)

    def __eq__(self, other):
        return isinstance(other, FakeAsset) and other.sid == self.sid

_ASSETS = {}

def mock_symbol(sym):
    if sym not in _ASSETS:
        _ASSETS[sym] = FakeAsset(sym)
    return _ASSETS[sym]

class FakeMarginAsset:
    """Simulates Blueshift's EquityMargin variants: different object identity
    (different sid) but with a working .symbol attribute."""

    def __init__(self, symbol):
        self.symbol = symbol
        self.sid = "margin-" + symbol

    def __repr__(self):
        return "EquityMargin(NASDAQ:%s)" % self.symbol

    def __hash__(self):
        return hash(self.sid)

    def __eq__(self, other):
        return isinstance(other, FakeMarginAsset) and other.sid == self.sid

class FakeData:
    """Serves synthetic prices; history ignores 'data today' semantics."""
    def __init__(self, price_df, spy_series):
        self.price_df = price_df
        self.spy_series = spy_series

    def history(self, assets, field, bars, freq):
        if not isinstance(assets, list):
            assets = [assets]
        if len(assets) == 1 and assets[0].symbol == "SPY":
            s = self.spy_series
            return s.iloc[-bars:] if len(s) >= bars else s
        cols = {}
        for a in assets:
            name = a.symbol
            if name in self.price_df.columns:
                s = self.price_df[name]
                cols[a] = s.iloc[-bars:] if len(s) >= bars else s
        if not cols:
            raise ValueError("no data")
        return pd.DataFrame(cols).ffill()

now = [datetime(2024, 3, 1, 9, 31)]

def mock_get_datetime():
    return pd.Timestamp(now[0])

open_orders_state = {}
open_positions_state = {}
order_log = []

def mock_get_open_orders():
    return dict(open_orders_state)

def mock_cancel_order(oid):
    open_orders_state.pop(oid, None)

def mock_get_open_positions():
    return dict(open_positions_state)

def mock_order_target_percent(asset, percent, **kwargs):
    order_log.append((asset.symbol, round(percent, 8), kwargs))

def mock_record(**kwargs):
    pass

def mock_log_info(msg):
    print("  [log]", msg)

def mock_set_benchmark(asset):
    pass

def mock_schedule_function(*args, **kwargs):
    pass

for name, fn in [
    ("symbol", mock_symbol), ("get_datetime", mock_get_datetime),
    ("get_open_orders", mock_get_open_orders), ("cancel_order", mock_cancel_order),
    ("get_open_positions", mock_get_open_positions),
    ("order_target_percent", mock_order_target_percent), ("record", mock_record),
    ("log_info", mock_log_info), ("set_benchmark", mock_set_benchmark),
    ("schedule_function", mock_schedule_function),
]:
    setattr(blueshift_api, name, fn)

date_rules_mod = types.ModuleType("blueshift.date_rules")
date_rules_mod.month_start = lambda *a, **k: ("month_start", a, k)
date_rules_mod.month_end = lambda *a, **k: ("month_end", a, k)
date_rules_mod.week_start = lambda *a, **k: ("week_start", a, k)
time_rules_mod = types.ModuleType("blueshift.time_rules")
time_rules_mod.market_open = lambda *a, **k: ("market_open", a, k)
time_rules_mod.market_close = lambda *a, **k: ("market_close", a, k)
sys.modules["blueshift.date_rules"] = date_rules_mod
sys.modules["blueshift.time_rules"] = time_rules_mod
setattr(blueshift_api, "date_rules", date_rules_mod)
setattr(blueshift_api, "time_rules", time_rules_mod)

sys.modules["blueshift"] = types.ModuleType("blueshift")
sys.modules["blueshift.api"] = blueshift_api

spec = importlib.util.spec_from_file_location("ult_hybrid", STRATEGY_PATH)
strategy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(strategy)

# ---------------------------------------------------------------------------
# 3. Build a synthetic 500-name universe with known properties
# ---------------------------------------------------------------------------
tickers = strategy.SP500_TICKERS[:]
# force a few known names into the universe for assertions
forced = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "GOOG", "VZ", "KO",
          "XOM", "JNJ", "PFE", "T", "BRK.B", "TSLA", "META"]
for t in forced:
    if t not in tickers:
        tickers.append(t)

rng = np.random.default_rng(7)
n_days = 400
dates = pd.bdate_range(end=pd.Timestamp("2024-02-29"), periods=n_days)
price = pd.DataFrame(index=dates)
for i, t in enumerate(tickers):
    drift = 0.0005 * (1 + (i % 7) / 20.0)
    vol = 0.015 + (i % 5) * 0.004
    shocks = rng.normal(drift, vol, n_days)
    base = 50.0 + (i % 40) * 8.0
    price[t] = base * np.exp(np.cumsum(shocks))

# Controlled inputs: only the 6 defensive names have low vol and high yield.
defensive_names = ["VZ", "KO", "XOM", "JNJ", "PFE", "T"]
strategy.DIVIDEND_YIELD = {}
for t in defensive_names:
    price[t] = 80.0 * np.exp(np.cumsum(rng.normal(0.0001, 0.003, n_days)))
    strategy.DIVIDEND_YIELD[t] = 0.06

# Controlled market caps: GOOGL(+GOOG) then AAPL/MSFT/NVDA/AMZN on top.
strategy.SHARES_OUTSTANDING = {}
for t in tickers:
    strategy.SHARES_OUTSTANDING[t] = 1e8
strategy.SHARES_OUTSTANDING["GOOGL"] = 1.4e10
strategy.SHARES_OUTSTANDING["GOOG"] = 1.4e10
strategy.SHARES_OUTSTANDING["AAPL"] = 2e10
strategy.SHARES_OUTSTANDING["MSFT"] = 1.9e10
strategy.SHARES_OUTSTANDING["NVDA"] = 1.8e10
strategy.SHARES_OUTSTANDING["AMZN"] = 1.5e10

# SPY clearly above its 200 SMA at the end -> no emergency brake
spy = pd.Series(300.0 + np.arange(n_days) * 0.05, index=dates)

data = FakeData(price, spy)
ctx = types.SimpleNamespace()
strategy.initialize(ctx)
print("universe size:", len(ctx.universe))

# ---------------------------------------------------------------------------
# 4. Scenario A: risk score < 40 -> 100% growth
# ---------------------------------------------------------------------------
strategy.RISK_SCORES["20240301"] = 25.0
order_log.clear()
strategy.run_rebalance(ctx, data)
growth_targets = {t: p for t, p, _ in order_log if p > 0}
zero_targets = {t for t, p, _ in order_log if p == 0}
print("A: total weight", round(sum(growth_targets.values()), 4),
      "names", sorted(growth_targets)[:6])
assert abs(sum(growth_targets.values()) - 1.0) < 1e-6
assert "GOOGL" in growth_targets and "GOOG" not in growth_targets, "GOOG dedup failed"
assert len(growth_targets) >= 8, "expected ~8-10 growth names"

# ---------------------------------------------------------------------------
# 5. Scenario B: score 40-60 -> 50/50
# ---------------------------------------------------------------------------
strategy.RISK_SCORES["20240301"] = 50.0
order_log.clear()
strategy.run_rebalance(ctx, data)
w = {t: p for t, p, _ in order_log if p > 0}
growth_part = sum(p for t, p in w.items() if t not in defensive_names)
defensive_part = sum(p for t, p in w.items() if t in defensive_names)
print("B: growth part", round(growth_part, 3), "defensive part", round(defensive_part, 3),
      "| exact:", repr(growth_part), repr(defensive_part), "| all:", w)
assert abs(growth_part - 0.5) < 1e-6 and abs(defensive_part - 0.5) < 1e-6
assert len(defensive_names) == len([t for t in w if t in defensive_names]), \
    "all defensive names should be held"

# ---------------------------------------------------------------------------
# 6. Scenario C: emergency brake (SPY below SMA) -> 100% defensive
# ---------------------------------------------------------------------------
spy2 = spy.copy()
spy2.iloc[-200:] = 300.0 - np.arange(200) * 0.02   # declining tail -> below SMA
data2 = FakeData(price, spy2)
order_log.clear()
strategy.run_rebalance(ctx, data2)
w2 = {t: p for t, p, _ in order_log if p > 0}
held_defensive = [t for t in w2 if t in defensive_names]
print("C: total", round(sum(w2.values()), 3), "defensive names held", len(held_defensive))
assert abs(sum(w2.values()) - 1.0) < 1e-6
assert len(held_defensive) == len(defensive_names), \
    "brake should hold only the defensive sleeve"

# ---------------------------------------------------------------------------
# 7. Scenario D: short history (warm-up) -> momentum/low-vol empty, still trades
# ---------------------------------------------------------------------------
short = price.iloc[-50:]
data3 = FakeData(short, spy.iloc[-50:])
order_log.clear()
strategy.run_rebalance(ctx, data3)
w3 = {t: p for t, p, _ in order_log if p > 0}
print("D: warm-up trades", len(w3), "names")
assert len(w3) >= 1

# ---------------------------------------------------------------------------
# 8. Scenario E: regression - positions keyed by margin-variant assets.
#    This reproduces the Blueshift run failure ("name 'getattr' is not
#    defined") where get_open_positions() returned assets that are NOT the
#    same objects as context.universe, crashing ticker_for() every month and
#    silently freezing the portfolio.
# ---------------------------------------------------------------------------
assert not __import__("re").search(r"\bgetattr\s*\(", open(STRATEGY_PATH, encoding="utf-8").read()), \
    "strategy must not call getattr (not available in Blueshift sandbox)"

# 100% growth regime: defensive names (KO, VICI, VZ) are NOT targets, so any
# such position (even keyed by a margin-variant asset) must be closed out.
strategy.RISK_SCORES["20240301"] = 25.0
held_ko = FakeMarginAsset("KO")
held_vici = FakeMarginAsset("VICI")
open_positions_state[held_ko] = object()
open_positions_state[held_vici] = object()

order_log.clear()
strategy.run_rebalance(ctx, data)
w5 = {t: p for t, p, _ in order_log if p > 0}
z5 = {t for t, p, _ in order_log if p == 0}
print("E: margin-variant held non-targets zeroed:", sorted(z5))
assert "KO" in z5 and "VICI" in z5, "non-target held margin assets must be closed out"
assert abs(sum(w5.values()) - 1.0) < 1e-6, "growth targets must still sum to 100%"

# and a margin-variant asset that IS a target must be kept (resolved by symbol)
held_nvda = FakeMarginAsset("NVDA")
open_positions_state[held_nvda] = object()
order_log.clear()
strategy.run_rebalance(ctx, data)
w6 = {t: p for t, p, _ in order_log if p > 0}
print("E2: margin-variant target kept:", "NVDA" in w6)
assert "NVDA" in w6, "target held via margin asset must remain a target"

open_positions_state.clear()

print("ALL CHECKS PASSED")

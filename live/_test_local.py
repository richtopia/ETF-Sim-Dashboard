"""Local tests for the paper-trading logic (no Alpaca API needed).

Run: python live/_test_local.py
"""

import importlib.util
import json
import sys
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "blueshift"))
sys.path.insert(0, str(ROOT / "backtrader"))

import alpaca_paper as ap  # noqa: E402

TEST_DATE = "2026-08-03"


def test_targets_match_backtest():
    """Targets computed from local data must equal the validated backtest
    logic on the same inputs."""
    prices = pd.read_csv(ap.PRICE_CACHE, index_col=0, parse_dates=True)
    prices = prices.loc[:pd.Timestamp(TEST_DATE)]
    universe = [t for t in ap.SP500_TICKERS if t in prices.columns]
    closes = prices[universe]
    spy_closes = prices["SPY"]
    dividends_df = None
    if ap.DIVIDENDS_LIVE.exists():
        dividends_df = pd.read_csv(ap.DIVIDENDS_LIVE, index_col=0,
                                   parse_dates=True)

    weights, score, def_pct = ap.compute_targets(
        closes, spy_closes, dividends_df, TEST_DATE)
    assert weights, "no targets computed"
    total = sum(weights.values())
    assert abs(total - 1.0) < 1e-6, "weights must sum to 100%: %s" % total
    assert 0.0 <= def_pct <= 1.0
    print("targets OK: score=%.1f def=%.2f names=%d"
          % (score, def_pct, len(weights)))

    # direct cross-check against the bt port on identical inputs
    ap.bt_port.CLOSES_MATRIX = closes
    ap.bt_port.SPY_SERIES = spy_closes
    ap.bt_port.DIVIDENDS_MATRIX = dividends_df
    w2, s2, d2 = ap.bt_port.build_targets(closes, spy_closes, "20260803")
    assert w2 == weights and s2 == score and d2 == def_pct, "mismatch vs bt port"
    print("matches backtrader port exactly: OK")
    return weights, closes


def test_build_orders():
    weights = {"AAPL": 0.1, "MSFT": 0.1, "VZ": 0.1}
    prices = {"AAPL": 200.0, "MSFT": 400.0, "VZ": 40.0}
    positions = {"AAPL": 60.0, "KO": 100.0}
    equity = 100000.0

    orders, targets = ap.build_orders(weights, prices, positions, equity)
    print("orders:", orders)
    print("targets:", targets)

    sides = [s for _, _, s in orders]
    assert sides.index("SELL") < sides.index("BUY") or "BUY" not in sides, \
        "sells must precede buys"
    assert "KO" in [s for s, _, _ in orders], "non-target position must be sold"
    assert targets["AAPL"] == int(0.1 * 100000 * 0.99 / 200), "AAPL shares"
    assert targets["MSFT"] == int(0.1 * 100000 * 0.99 / 400), "MSFT shares"
    assert all(q == int(q) for _, q, _ in orders), "whole shares"
    print("order building: OK")


def test_reconcile():
    import tempfile
    targets_file = Path(tempfile.mkdtemp()) / "targets.json"
    targets_file.write_text(json.dumps({
        "date": "2026-08-03",
        "target_qty": {"AAPL": 100.0, "MSFT": 50.0},
    }))
    ok = ap.reconcile_report(targets_file, {"AAPL": 100.0, "MSFT": 49.0})
    assert any("MISMATCH" in l for l in ok), "should flag MSFT diff"
    ok2 = ap.reconcile_report(targets_file, {"AAPL": 100.0, "MSFT": 50.0})
    assert any(l.startswith("OK") for l in ok2), "should pass"
    print("reconcile: OK")


def test_dry_run():
    ap.LOG_DIR.mkdir(parents=True, exist_ok=True)
    ap.run_dry(TEST_DATE)
    print("dry run: OK")


def test_retry():
    """Transient network errors must not kill a run: verify the retry helper
    retries and succeeds (the RemoteDisconnected failure seen on the NAS)."""
    import types

    calls = {"n": 0}

    class FakeDataClient:
        def get_stock_bars(self, req):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise ConnectionError("Remote end closed connection")
            idx = pd.MultiIndex.from_product(
                [["AAPL", "MSFT"], [pd.Timestamp("2026-08-10")]],
                names=["symbol", "timestamp"])
            df = pd.DataFrame({"close": [100.0, 200.0]}, index=idx)
            return types.SimpleNamespace(df=df)

    class FakeTradingClient:
        pass

    broker = ap.AlpacaBroker.__new__(ap.AlpacaBroker)
    broker.data = FakeDataClient()
    broker.trading = FakeTradingClient()

    closes = ap.with_retry(
        lambda: broker.fetch_closes(["AAPL", "MSFT"],
                                    date(2026, 8, 11)),
        retries=4, delay=0.01, backoff=1.0, what="test")
    assert closes is not None and "AAPL" in closes.columns
    assert calls["n"] == 3, "expected 2 failures + 1 success, got %d" % calls["n"]
    print("retry logic: OK (%d attempts)" % calls["n"])


if __name__ == "__main__":
    weights, closes = test_targets_match_backtest()
    test_build_orders()
    test_reconcile()
    test_dry_run()
    test_retry()
    print("ALL LIVE-PAPER TESTS PASSED")

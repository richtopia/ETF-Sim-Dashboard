"""Offline regression and CLI integration tests; no network data required."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pandas_market_calendars as mcal

import backtest_engine as engine
import run_backtest as cli
from backtest_validation import (
    CASH, DataQualityError, execute_target, load_market_caps, market_caps_at,
    mark_positions, require_series, usd_prices,
)


class AccountingTests(unittest.TestCase):
    def test_next_close_and_rebalance_drift(self):
        dates = pd.bdate_range("2025-01-02", periods=5)
        px = pd.DataFrame({"A": [100, 110, 121, 121, 121],
                           "B": [50, 50, 50, 80, 100]}, index=dates)
        values, log = engine.simulate_portfolio(px, {"A": 1, "B": 1},
            [dates[0], dates[3]], "top_n_by_market_cap", 2, "equal",
            transaction_cost_bps=0)
        # Buy at second close: 5000 A + 5000 B. Third day A +10%.
        # Fourth day B +60%, but signal executes fifth close AFTER B +25%.
        np.testing.assert_allclose(values, [10000, 10000, 10500, 13500, 15500])
        self.assertEqual(log[0]["signal_date"], dates[0].strftime("%Y-%m-%d"))
        self.assertEqual(log[0]["date"], dates[1].strftime("%Y-%m-%d"))
        self.assertAlmostEqual(log[1]["turnover"], 4500 / (2 * 15500), places=4)

    def test_missing_held_quote_aborts_not_vanishes_loss(self):
        idx = pd.bdate_range("2025-01-02", periods=5)
        px = pd.DataFrame({"X": [100, 80, np.nan, 40, 40]}, index=idx)
        with self.assertRaisesRegex(DataQualityError, "Unpriced held position X"):
            engine.simulate_portfolio(px, {"X": 1}, [idx[0]],
               "top_n_by_market_cap", 1, "equal", transaction_cost_bps=0)

    def test_explicit_delisting_proceeds(self):
        idx = pd.bdate_range("2025-01-02", periods=5)
        px = pd.DataFrame({"X": [100, 80, np.nan, np.nan, np.nan]}, index=idx)
        values, _ = engine.simulate_portfolio(px, {"X": 1}, [idx[0]],
            "top_n_by_market_cap", 1, "equal", transaction_cost_bps=0,
            delistings={idx[2]: {"X": -.5}})
        np.testing.assert_allclose(values, [10000, 10000, 5000, 5000, 5000])
        values, _ = engine.simulate_portfolio(px, {"X": 1}, [idx[0]],
            "top_n_by_market_cap", 1, "equal", transaction_cost_bps=0,
            delistings={idx[2]: {"X": -1}})
        np.testing.assert_allclose(values, [10000, 10000, 0, 0, 0])
        self.assertEqual(engine.compute_metrics(values)["total_return_pct"], -100)

    def test_actual_buy_and_sell_costs(self):
        d = pd.Timestamp("2025-01-02")
        p, v, turnover = execute_target({}, 10000, {"A": 1}, {"A": 100}, d, 10)
        self.assertAlmostEqual(v, 10000/1.001)
        self.assertEqual(turnover, 1)
        p, v, turnover = execute_target(p, v, {"B": 1}, {"B": 1}, d, 10)
        self.assertAlmostEqual(v, (10000/1.001) * .999/1.001)
        self.assertAlmostEqual(sum(p.values()), v)
        self.assertEqual(turnover, 1)

    def test_benchmark_no_preinception_or_warmup(self):
        idx = pd.bdate_range("2025-01-02", periods=5)
        p = pd.Series([np.nan, np.nan, 10, 20, 25], index=idx)
        v = engine.simulate_benchmark(p)
        np.testing.assert_allclose(v, [10000, 20000, 25000])
        self.assertEqual(v.index[0], idx[2])
        p.iloc[3] = np.nan
        with self.assertRaises(DataQualityError):
            engine.simulate_benchmark(p)

    def test_cap_unadjusted_and_dated_and_share_classes(self):
        idx = pd.bdate_range("2025-01-02", periods=3)
        px = pd.DataFrame({"A": [100, 100, 100], "B": [200, 200, 200]}, index=idx)
        adj = px.copy(); adj.A = 10; adj.B = 20
        caps = pd.DataFrame({"A": [200, 200, 20], "B": [100, 100, 500]}, index=idx)
        v, log = engine.simulate_portfolio(adj, caps, [idx[0]],
            "top_n_by_market_cap", 1, "equal", unadj_prices=px, transaction_cost_bps=0)
        self.assertEqual(log[0]["holdings"][0]["ticker"], "A")
        self.assertEqual(engine.select_top_n_by_market_cap(px, caps, idx[-1], 1), ["B"])
        self.assertEqual(engine.select_top_n_by_market_cap(pd.DataFrame({"GOOG": [100]}, index=idx[:1]), {"GOOG": 1}, idx[0], 1), ["GOOG"])
        # Different total-return adjustments must not change cap rank.
        _, log = engine.simulate_portfolio(adj, {"A": 3, "B": 1}, [idx[0]],
            "top_n_by_market_cap", 1, "equal", unadj_prices=px)
        self.assertEqual(log[0]["holdings"][0]["ticker"], "A")

    def test_market_cap_no_backfill_or_indefinite_carry(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cap.csv"
            p.write_text("available_date,ticker,market_cap_usd\n2025-01-03,X,100\n2025-01-14,X,200\n")
            caps = load_market_caps(p, pd.date_range("2025-01-02","2025-01-15"))
            self.assertTrue(np.isnan(caps.iloc[0, 0]))
            self.assertEqual(caps.loc["2025-01-03", "X"], 100)
            self.assertTrue(np.isnan(caps.loc["2025-01-13", "X"]))
            self.assertEqual(caps.loc["2025-01-14", "X"], 200)

    def test_macro_vintage_first_release_not_revision(self):
        from generate_risk_kpi import load_first_release
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "NFCI.csv"
            p.write_text("observation_date,available_date,value\n2025-01-01,2025-01-08,1\n2025-01-01,2025-02-01,9\n2025-01-08,2025-01-15,2\n")
            actual = load_first_release(p)
            np.testing.assert_allclose(actual.values,[1,2])
            self.assertListEqual(actual.index.strftime("%Y-%m-%d").tolist(),["2025-01-09","2025-01-16"])

    def test_fx_pence_and_usd_returns(self):
        idx = pd.DatetimeIndex(["2025-01-02", "2025-01-03", "2025-01-06"])
        p = pd.DataFrame({"ABC.L":[100, 100, 100], "GBPUSD=X":[1.2, 1.5, 2.0]}, index=idx)
        adj, close = usd_prices(p,p,["ABC.L"])
        self.assertAlmostEqual(adj["ABC.L"].iloc[1], 1.2)
        self.assertAlmostEqual(adj["ABC.L"].iloc[2], 1.5)
        self.assertAlmostEqual(adj["ABC.L"].pct_change(fill_method=None).iloc[2], .25)
        self.assertAlmostEqual(close["ABC.L"].iloc[2], 1.5)

    def test_cap_infeasible_keeps_cash(self):
        p = pd.DataFrame({"A": [1, 2, 3]}, index=pd.bdate_range("2025-01-02",periods=3))
        w = engine.compute_inverse_vol_weights(p, ["A"], p.index[-1], max_weight=.2)
        self.assertEqual(w, {"A": .2})
        positions, value, _ = execute_target({}, 10000, w, {"A": 3}, p.index[-1], 0)
        self.assertEqual(positions[CASH], 8000)
        self.assertEqual(sum(positions.values()), value)

    def test_momentum_excludes_missing_latest_quote(self):
        idx = pd.bdate_range("2024-01-01", periods=252)
        prices = pd.DataFrame({"A": np.linspace(1, 10, 252), "B": np.linspace(2,3,252)}, index=idx)
        prices.loc[idx[-1], "A"] = np.nan
        self.assertEqual(engine.select_top_n_by_momentum(prices, idx[-1], 2), ["B"])

    def test_metrics_short_and_daily_excess(self):
        idx = pd.bdate_range("2025-01-02", periods=4)
        v = pd.Series([10000, 10200, 9900, 10300], index=idx)
        rf = pd.Series([.0001, .0002, .0003, .0004], index=idx)
        m = engine.compute_metrics(v, rf)
        excess = v.pct_change(fill_method=None).dropna() - rf.iloc[1:]
        self.assertAlmostEqual(m["sharpe_ratio"], round(excess.mean()/excess.std()*np.sqrt(252),2))
        self.assertEqual(engine.compute_metrics(v.iloc[:2],rf)["volatility_pct"], 0)
        self.assertEqual(engine.compute_monthly_returns(v)[0]["return"], 3.0)

    def test_calendar_does_not_fill_missing_signal(self):
        d = pd.bdate_range("2025-01-02",periods=3)
        with self.assertRaisesRegex(DataQualityError,"VIX"):
            require_series(pd.Series([20, np.nan, 30],index=d),d,"VIX")

    def test_foreign_holiday_does_not_allow_sale(self):
        idx = pd.DatetimeIndex(["2025-12-23","2025-12-24","2025-12-26","2025-12-29"])
        px = pd.DataFrame({"ABC.L":[100,100,np.nan,100],"GBPUSD=X":[1.2]*4},index=idx)
        adj, raw, op = usd_prices(px,px,["ABC.L"],return_open=True)
        self.assertFalse(op.at[idx[2], "ABC.L"])  # UK Boxing Day, US open
        self.assertAlmostEqual(adj.at[idx[2], "ABC.L"], 1.2)
        px.loc[idx[1], "ABC.L"] = np.nan
        adj, _, _ = usd_prices(px,px,["ABC.L"],return_open=True)
        self.assertTrue(np.isnan(adj.at[idx[2], "ABC.L"]))  # missing actual open isn't holiday-filled


class FakeMembership:
    def __init__(self, current):
        self.current = current
        self.former = []
        self.former_names = {}
        self.former_shares = {}
        self.former_sectors = {}
    def members_as_traded(self, date):
        return set(self.current)
    def eligible(self, date, columns):
        return [t for t in columns if t in self.current]


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.start, self.end = "2025-01-15", "2025-05-30"
        self.idx = mcal.get_calendar("NYSE").schedule("2023-12-12", self.end).index
        self.groups = {u: [f"{u.upper()}{i}" for i in range(14)] for u in ("sp500","efa","eem")}
        self.tickers = sum(self.groups.values(),[]) + ["SPY","EFA","EEM","VT","OEF","IAU","^VIX","IEF"]
        rng = np.random.default_rng(42)
        self.px = pd.DataFrame(100*np.exp(np.cumsum(rng.normal(.001, .008, (len(self.idx), len(self.tickers))),axis=0)),
            index=self.idx, columns=self.tickers)
        self.px["^VIX"] = np.where(np.arange(len(self.idx))%35 < 12, 30.0, 15.0)
        self.scores = pd.Series(np.where(np.arange(len(self.idx))%35 < 12, 60.0, 20.0),index=self.idx)
        self.sleeve = {"dtb3": pd.Series(4.0,index=self.idx), "gold_price": self.px.IAU,
                       "gold_weight": pd.Series(.5,index=self.idx)}
        self.sectors = {t: str(i%7) for i,t in enumerate(self.groups["sp500"])}
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.risk_path = Path(self.dir.name)/"risk.json"
        self.risk_path.write_text(json.dumps({"meta":{"macro_vintage":"latest_revised"}}))
        self.out = Path(self.dir.name)/"results.json"
        def fetch(tickers, start, end, **kwargs):
            data = self.px.loc[start:pd.Timestamp(end)-pd.Timedelta(days=1), self.px.columns.intersection(tickers)]
            self.assertFalse(kwargs["use_cache"])  # CLI --no-cache reaches data provider
            return data, data*0, data.copy()
        self.fetch = fetch
        for target, kw in [
            ("get_universe", {"side_effect":self.groups.__getitem__}),
            ("SP500Membership", {"side_effect":FakeMembership}),
            ("get_all_ticker_names", {"return_value":{}}),
            ("get_sp500_sectors", {"return_value":self.sectors}),
            ("fetch_prices_and_dividends", {"side_effect":self.fetch}),
            ("fetch_shares_outstanding", {"side_effect":lambda t, **kw:{k:1e8 for k in t}}),
            ("load_risk_kpi_scores", {"return_value":self.scores}),
            ("load_curve_resteepening_scores", {"return_value":self.scores}),
            ("load_defensive_sleeve", {"return_value":self.sleeve}),
            ("fetch_single_ticker_series", {"return_value":self.px.IEF}),
        ]:
            patcher = patch.object(engine,target,**kw); patcher.start(); self.addCleanup(patcher.stop)

    def call_cli(self):
        argv = ["run_backtest.py","--start",self.start,"--end",self.end,
                "--output",str(self.out),"--risk-kpi-file",str(self.risk_path),
                "--allow-biased-data","--no-cache"]
        with patch.object(sys,"argv",argv):
            cli.main()

    def test_all_eight_strategies_and_six_benchmarks(self):
        self.call_cli()
        data = json.loads(self.out.read_text())
        self.assertEqual(len(data["etfs"]),8)
        self.assertEqual(len(data["benchmarks"]),6)
        self.assertEqual(data["meta"]["coverage"]["status"],"passed")
        self.assertEqual(data["meta"]["data_quality"],"exploratory")
        for item in data["etfs"] + data["benchmarks"]:
            self.assertEqual(item["timeseries"]["dates"][0],self.start)
            self.assertEqual(item["timeseries"]["values"][0],10000)
            self.assertTrue(np.isfinite(item["timeseries"]["values"]).all())
        for item in data["etfs"]:
            self.assertTrue(item["holdings_log"])
            for h in item["holdings_log"]:
                self.assertLess(h["signal_date"],h["date"])
                self.assertAlmostEqual(sum(x["weight"] for x in h["holdings"]),1,places=3)
        # At least two distinct variants; VIX signal intentionally cycles.
        items = {x["name"]:x for x in data["etfs"]}
        self.assertNotEqual(items["Ult-VIX"]["timeseries"],items["Ult-200SMA"]["timeseries"])
        self.assertEqual(json.loads(self.out.with_suffix(".coverage.json").read_text())["status"],"passed")

    def test_provider_failure_does_not_replace_results(self):
        self.out.write_text('{"old":true}')
        self.px.drop(columns=["^VIX"],inplace=True)
        with self.assertRaises(SystemExit) as error:
            self.call_cli()
        self.assertEqual(error.exception.code,1)
        self.assertEqual(json.loads(self.out.read_text()),{"old":True})
        manifest = json.loads(self.out.with_suffix(".coverage.json").read_text())
        self.assertEqual(manifest["status"],"failed")
        self.assertIn("VIX",manifest["error"])

    def test_sparse_universe_rejected(self):
        self.px.drop(columns=self.groups["sp500"][5:],inplace=True)
        with self.assertRaises(SystemExit):
            self.call_cli()
        manifest = json.loads(self.out.with_suffix(".coverage.json").read_text())
        self.assertIn("minimum",manifest["error"])
        self.assertEqual(manifest["rebalances"]["MAG 10"][0]["members"],14)
        self.assertEqual(manifest["rebalances"]["MAG 10"][0]["priced"],5)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()

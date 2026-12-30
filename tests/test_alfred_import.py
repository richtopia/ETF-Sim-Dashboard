"""Offline tests for the ALFRED API adapter and risk-generator integration."""
import contextlib
import csv
from datetime import date, timedelta
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
import pandas_market_calendars as mcal
import requests

import import_alfred as alfred
import generate_risk_kpi as risk


def record(obs, available, value):
    return {"date": obs, "realtime_start": available, "realtime_end": "9999-12-31", "value": str(value)}


class Response:
    def __init__(self, payload=None, status=200, headers=None):
        self.payload, self.status_code, self.headers = payload, status, headers or {}
    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, records, fail_sid=None):
        self.records, self.fail_sid = records, fail_sid
        self.calls = []
        self.closed = False
    def get(self, url, params, timeout):
        self.calls.append((url, dict(params), timeout))
        if self.fail_sid == params["series_id"]:
            return Response(status=403)
        records = self.records[params["series_id"]] if isinstance(self.records, dict) else self.records
        offset, limit = params["offset"], params["limit"]
        return Response({"output_type": 4, "count": len(records), "offset": offset,
                         "observations": records[offset:offset+limit]})
    def close(self):
        self.closed = True


class ImporterTests(unittest.TestCase):
    def setUp(self):
        self.rows = [record("2004-01-01","2019-10-04",1.0),
                     record("2004-02-01","2019-10-04",2.0),
                     record("2019-10-01","2019-11-01",3.0),
                     record("2019-11-01","2019-12-01",".")]
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "alfred"

    def test_paginated_initial_release_and_late_backfill(self):
        fake = FakeSession(self.rows)
        rows, missing = alfred.download_series(fake, "test_fake_key", "NFCI",
                                                "2000-01-01","2020-01-01",page_size=2)
        self.assertEqual(len(fake.calls), 2)
        for url, params, _ in fake.calls:
            self.assertEqual(url, alfred.API_URL)
            self.assertEqual(params["output_type"], 4)
            self.assertEqual(params["realtime_start"], "1776-07-04")
            self.assertEqual(params["realtime_end"], "2020-01-01")
            self.assertEqual(params["observation_start"], "2000-01-01")
        self.assertEqual([x[1]["offset"] for x in fake.calls], [0,2])
        self.assertEqual(rows[0], ("2004-01-01","2019-10-04",1.0))
        self.assertEqual(missing, 1)
        summary=alfred.summarize(rows,missing)
        self.assertEqual(summary["first_usable_date"], "2019-10-05")
        self.assertEqual(summary["collapsed_or_late_observations"],1)
        self.assertEqual(summary["largest_same_day_release_batch"],2)

    def test_rejects_future_release_and_duplicates(self):
        for rows in ([record("2004-01-01","2020-01-02",1)],
                     [record("2004-01-01","2003-12-01",1)],
                     [self.rows[0],self.rows[0]],
                     [record("2004-01-01","2019-01-02","NaN")]):
            with self.subTest(rows=rows):
                with self.assertRaises(alfred.AlfredImportError):
                    alfred.download_series(FakeSession(rows),"fake","NFCI","2000-01-01","2020-01-01")

    def test_rejects_wrong_output_type_or_truncated_page(self):
        for payload in (
            {"output_type":1,"count":1,"offset":0,"observations":[self.rows[0]]},
            {"output_type":4,"count":2,"offset":0,"observations":[]},
        ):
            with patch.object(alfred, "request_page", return_value=payload):
                with self.assertRaises(alfred.AlfredImportError):
                    alfred.download_series(None,"fake","NFCI","2000-01-01","2020-01-01")

    def test_failure_redacts_key_and_retry(self):
        secret = "not-a-real-key-never-log"
        session = FakeSession(self.rows)
        with patch.object(session, "get", side_effect=requests.ConnectionError(f"https://example/?api_key={secret}")), patch.object(alfred.time, "sleep"):
            with self.assertRaises(alfred.AlfredImportError) as err:
                alfred.request_page(session, {"api_key":secret}, "NFCI")
        self.assertNotIn(secret,str(err.exception))
        with patch.object(session, "get", side_effect=[Response(status=429),Response({"good":True})]), patch.object(alfred.time,"sleep"):
            self.assertEqual(alfred.request_page(session,{"api_key":secret},"NFCI"),{"good":True})

    def test_staged_import_verification_and_failed_refresh_preserve_prior(self):
        snapshot = alfred.import_data("fake-secret", self.out, "2000-01-01","2020-01-01",session=FakeSession(self.rows))
        self.assertEqual(set(snapshot["series"]),set(alfred.SERIES_IDS))
        self.assertEqual(snapshot["status"],"complete")
        before = {p.name:p.read_bytes() for p in self.out.iterdir()}
        self.assertNotIn(b"fake-secret",before[alfred.MANIFEST_NAME])
        self.assertEqual(snapshot,alfred.verify_bundle(self.out))
        with self.assertRaises(alfred.AlfredImportError):
            alfred.import_data("fake-secret",self.out,"2000-01-01","2020-01-01",session=FakeSession(self.rows,fail_sid="DTB3"))
        self.assertEqual(before,{p.name:p.read_bytes() for p in self.out.iterdir()})
        with open(self.out/"DTB3.csv","a") as f:
            f.write("2020-01-01,2020-01-01,999\n")
        with self.assertRaisesRegex(alfred.AlfredImportError,"checksum"):
            alfred.verify_bundle(self.out)

    def test_cli_requires_key_but_check_only_does_not(self):
        with patch.dict(os.environ,{},clear=True), contextlib.redirect_stderr(io.StringIO()) as stderr:
            rc=alfred.main(["--output-dir",str(self.out)])
        self.assertEqual(rc,1)
        self.assertIn("FRED_API_KEY",stderr.getvalue())
        self.assertFalse(self.out.exists())
        with patch.dict(os.environ,{"FRED_API_KEY":"dummy"}), patch.object(alfred.requests,"Session",return_value=FakeSession(self.rows)), contextlib.redirect_stdout(io.StringIO()) as stdout:
            rc=alfred.main(["--output-dir",str(self.out),"--as-of","2020-01-01"])
        self.assertEqual(rc,0)
        self.assertIn("First usable",stdout.getvalue())
        with patch.dict(os.environ,{},clear=True), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(alfred.main(["--output-dir",str(self.out),"--check-only"]),0)

    def test_risk_loader_does_not_double_lag(self):
        alfred.import_data("fake",self.out,"2000-01-01","2020-01-01",session=FakeSession(self.rows))
        with patch.object(risk,"FIRST_RELEASE_DIR",str(self.out)):
            first=risk.download_fred("NFCI")
            self.assertEqual(first.index[0],pd.Timestamp("2019-10-05"))
            self.assertEqual(first.iloc[0],2.0)
            later=risk.release_series(first,lambda _:pd.Timestamp("2099-01-01"))
            pd.testing.assert_series_equal(first,later)
            aligned=risk.align_to_trading_days(first,pd.DatetimeIndex(["2004-01-01","2019-10-04","2019-10-07"]))
            self.assertTrue(np.isnan(aligned.iloc[0]))
            self.assertTrue(np.isnan(aligned.iloc[1]))
            self.assertEqual(aligned.iloc[2],2.0)

    def test_invalid_manual_vintage_file_is_rejected(self):
        p = Path(self.tmp.name)/"bad.csv"
        for data in (
            "2024-01-01,2024-01-02,not-a-number",
            "2024-01-01,2023-12-31,1",
            "2024-01-01,,1",
            "2024-01-01,2024-01-02,1\n2024-01-01,2024-01-02,2",
        ):
            p.write_text("observation_date,available_date,value\n"+data+"\n")
            with self.subTest(data=data):
                with self.assertRaises(risk.DataError):
                    risk.load_first_release(p)

    def test_generator_rejects_manifest_cutoff_or_corruption_before_download(self):
        alfred.import_data("fake",self.out,"2000-01-01","2020-01-01",session=FakeSession(self.rows))
        output = self.out.parent/"risk.json"
        output.write_text('{"old":true}')
        with patch.object(risk,"build") as build, patch.object(risk,"FIRST_RELEASE_DIR",None), patch.object(risk,"EVAL_START","2004-01-01"), patch.object(risk,"EVAL_END",None):
            self.assertEqual(risk.main(["--fred-first-releases",str(self.out),"--eval-end","2020-01-02","--output",str(output)]),1)
            build.assert_not_called()
            (self.out/"NFCI.csv").write_text("corrupted")
            self.assertEqual(risk.main(["--fred-first-releases",str(self.out),"--output",str(output)]),1)
            build.assert_not_called()
        self.assertEqual(json.loads(output.read_text()),{"old":True})


class EndToEndVintageTests(unittest.TestCase):
    def test_fixture_import_through_actual_generator(self):
        # Enough historical *available* samples for the 756-trading-day and
        # 36-month percentile warm-ups. Every macro value passes the importer
        # and generator, with only the external API/market downloads mocked.
        cal = mcal.get_calendar("NYSE").schedule("2000-01-01","2006-12-29").index
        daily = [record(d.strftime("%Y-%m-%d"),d.strftime("%Y-%m-%d"),1 + j/10000)
                 for j,d in enumerate(cal)]
        monthly = [record(d.strftime("%Y-%m-%d"),(d+pd.Timedelta(days=10)).strftime("%Y-%m-%d"),1+j/1000)
                   for j,d in enumerate(pd.date_range("2000-01-01","2006-12-01",freq="MS"))]
        monthly_ids = {"SAHMREALTIME","GACDFSA066MSFRBPHI","GACDISA066MSFRBNY","CFNAI"}
        series = {sid:(monthly if sid in monthly_ids else daily) for sid in alfred.SERIES_IDS}
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp)/"alfred"
            out=Path(temp)/"risk.json"
            alfred.import_data("fake",folder,"2000-01-01","2006-12-31",session=FakeSession(series))
            quotes=pd.Series(np.linspace(100,200,len(cal)),index=cal)
            def adj(ticker):
                if ticker=="GLD":
                    return quotes.loc["2004-11-18":]
                return quotes
            with patch.object(risk,"download_yahoo",return_value=quotes), patch.object(risk,"download_yahoo_adjusted",side_effect=adj), patch.object(risk,"FIRST_RELEASE_DIR",None), patch.object(risk,"EVAL_START","2004-01-01"), patch.object(risk,"EVAL_END",None):
                # Later start gives monthly vintage percentile enough warmup.
                self.assertIn(risk.main(["--fred-first-releases",str(folder),"--eval-start","2005-01-01","--output",str(out)]),(None,0))
            generated=json.loads(out.read_text())
            self.assertEqual(generated["dates"][0],"2005-01-03")
            self.assertEqual(generated["dates"][-1],"2006-12-29")
            self.assertEqual(generated["meta"]["macro_vintage"],"point_in_time")
            self.assertEqual(generated["meta"]["alfred_snapshot_as_of"],"2006-12-31")
            self.assertEqual(set(generated["meta"]["alfred_series_sha256"]),set(alfred.SERIES_IDS))
            self.assertTrue(all(v is not None for v in generated["composite"]))


if __name__=="__main__":
    unittest.main()

#!/usr/bin/env python3
"""Download the initial-release macro series used by generate_risk_kpi.py.

Official API: https://fred.stlouisfed.org/docs/api/fred/series_observations.html
ALFRED format: https://alfred.stlouisfed.org/help/downloaddata#outputformats

The API's output_type=4 returns the first archived value for each observation.
Its row-level realtime_start is the availability date ALFRED records. Never
replace that with the observation date, apply an inferred lag, or download
today's revised values as a fallback. A late archive backfill remains late.
Availability can be conservative if ALFRED lacks the original release date.

Usage: set FRED_API_KEY in your environment, then python import_alfred.py.
No credentials or generated datasets belong in Git.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import time

import requests


SERIES_IDS = (
    "BAA10Y", "NFCI", "T10Y2Y", "SAHMREALTIME", "DFF",
    "GACDFSA066MSFRBPHI", "GACDISA066MSFRBNY", "CFNAI",
    "DGS2", "DFII10", "DTB3",
)
API_URL = "https://api.stlouisfed.org/fred/series/observations"
DEFAULT_OUTPUT = Path(__file__).resolve().parent / "cache" / "alfred_first_releases"
FIELDS = ("observation_date", "available_date", "value")
MANIFEST_NAME = "manifest.json"
SCHEMA_VERSION = 1
PAGE_SIZE = 10000


class AlfredImportError(RuntimeError):
    """Actionable importer failure. Do not include API keys or request URLs."""


def iso_date(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
        return parsed
    except (TypeError, ValueError):
        raise AlfredImportError("Dates must be ISO YYYY-MM-DD") from None


def request_page(session, params, series_id):
    """Retry temporary failures; never log exception URLs (they include the key)."""
    for attempt in range(4):
        try:
            response = session.get(API_URL, params=params, timeout=(10, 60))
        except requests.RequestException:
            if attempt == 3:
                raise AlfredImportError(f"{series_id}: network request failed after retries") from None
            time.sleep(2 ** attempt)
            continue
        if response.status_code == 429 or 500 <= response.status_code < 600:
            if attempt == 3:
                raise AlfredImportError(f"{series_id}: HTTP {response.status_code} after retries")
            try:
                delay = min(60, max(2 ** attempt, float(response.headers.get("Retry-After", 0))))
            except (TypeError, ValueError):
                delay = 2 ** attempt
            time.sleep(delay)
            continue
        if response.status_code == 400:
            raise AlfredImportError(f"{series_id}: HTTP 400; check your FRED_API_KEY and requested series/date bounds")
        if response.status_code in (401, 403):
            raise AlfredImportError(f"{series_id}: HTTP {response.status_code}; check your FRED_API_KEY and API access")
        if response.status_code != 200:
            raise AlfredImportError(f"{series_id}: HTTP {response.status_code}")
        try:
            result = response.json()
        except (ValueError, TypeError):
            raise AlfredImportError(f"{series_id}: invalid API JSON response") from None
        if not isinstance(result, dict) or "error_code" in result:
            raise AlfredImportError(f"{series_id}: unexpected API error response")
        return result
    raise AlfredImportError(f"{series_id}: request failed")


def download_series(session, api_key, series_id, observation_start, as_of, page_size=PAGE_SIZE):
    """Fetch every page of initial releases; reject malformed or changing results."""
    start, cutoff = iso_date(observation_start), iso_date(as_of)
    if start > cutoff:
        raise AlfredImportError("Observation start is after as-of cutoff")
    if not 1 <= page_size <= 100000:
        raise AlfredImportError("Invalid page size")
    offset = 0
    expected_count = None
    rows = []
    seen_dates = set()
    missing = 0
    while True:
        payload = request_page(session, {
            "api_key": api_key,
            "series_id": series_id,
            "file_type": "json",
            "output_type": 4,
            # Use earliest possible vintage to avoid clipping the initial release date.
            "realtime_start": "1776-07-04",
            "realtime_end": as_of,
            "observation_start": observation_start,
            "observation_end": as_of,
            "units": "lin",
            "sort_order": "asc",
            "limit": page_size,
            "offset": offset,
        }, series_id)
        try:
            count = int(payload["count"])
            returned_offset = int(payload["offset"])
            output_type = int(payload["output_type"])
            observations = payload["observations"]
            if output_type != 4 or returned_offset != offset or count < 0 or not isinstance(observations, list):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            raise AlfredImportError(f"{series_id}: API returned unexpected pagination or non-initial-release data") from None
        if expected_count is None:
            expected_count = count
        if expected_count != count or offset + len(observations) > count:
            raise AlfredImportError(f"{series_id}: response count changed while paging; retry the import")
        if not observations and offset < count:
            raise AlfredImportError(f"{series_id}: prematurely empty page at offset {offset}")

        for record in observations:
            try:
                obs = iso_date(record["date"])
                release = iso_date(record["realtime_start"])
                raw = record["value"]
                # Missing observations are explicit; never invent a first-release value.
                if obs in seen_dates:
                    raise AlfredImportError(f"{series_id}: repeated observation {obs}")
                seen_dates.add(obs)
                if not start <= obs <= cutoff or not obs <= release <= cutoff:
                    raise AlfredImportError(f"{series_id}: invalid observation/release dates at {obs}")
                if raw == "." or raw is None:
                    missing += 1
                    continue
                if isinstance(raw, bool):
                    raise ValueError
                val = float(raw)
                if not math.isfinite(val):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise AlfredImportError(f"{series_id}: malformed observation in API response") from None
            rows.append((obs.isoformat(), release.isoformat(), val))
        offset += len(observations)
        if offset == count:
            break

    if not rows:
        raise AlfredImportError(f"{series_id}: no valid initial releases in requested period; use a later as-of date or inspect ALFRED coverage")
    rows.sort(key=lambda r: r[0])
    return rows, missing


def summarize(rows, missing):
    """Report vintage coverage separately from observation-period coverage."""
    releases = Counter(row[1] for row in rows)
    release_dates = sorted(releases)
    # The generator's frozen, release-date timeline retains the newest reference
    # period at any release; the many historical observations archived together
    # are NOT independent historical signals or prior warmup samples.
    eligible = []
    newest = ""
    by_release = {}
    for obs, release, _ in rows:
        by_release[release] = max(by_release.get(release, ""), obs)
    for release in release_dates:
        if by_release[release] > newest:
            eligible.append(release)
            newest = by_release[release]
    return {
        "observations": len(rows),
        "missing_observations": missing,
        "observation_start": rows[0][0],
        "observation_end": rows[-1][0],
        "first_archived_release": release_dates[0],
        "last_archived_release": release_dates[-1],
        "usable_release_days": len(eligible),
        "first_usable_date": (iso_date(eligible[0]) + timedelta(days=1)).isoformat(),
        "last_usable_date": (iso_date(eligible[-1]) + timedelta(days=1)).isoformat(),
        "largest_same_day_release_batch": max(releases.values()),
        "collapsed_or_late_observations": len(rows) - len(eligible),
    }


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_json_atomic(path, payload):
    path = Path(path)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        name = temp.name
        json.dump(payload, temp, indent=2, allow_nan=False)
        temp.write("\n")
    try:
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def verify_bundle(directory):
    """Validate importer-managed corpus before use, without network or credentials."""
    directory = Path(directory)
    try:
        manifest = json.loads((directory / MANIFEST_NAME).read_text(encoding="utf-8"))
        if (manifest["status"] != "complete" or manifest["schema_version"] != SCHEMA_VERSION
                or manifest["output_type"] != 4 or manifest["source"] != "ALFRED"
                or set(manifest["series"]) != set(SERIES_IDS)):
            raise ValueError
        if iso_date(manifest["observation_start"]) > iso_date(manifest["as_of"]):
            raise ValueError
        fetched = datetime.fromisoformat(manifest["fetched_at_utc"])
        if fetched.tzinfo is None:
            raise ValueError
        for series in SERIES_IDS:
            info = manifest["series"][series]
            if int(info["observations"]) <= 0 or int(info["usable_release_days"]) <= 0:
                raise ValueError
            for field in ("first_archived_release", "last_archived_release", "first_usable_date", "last_usable_date"):
                iso_date(info[field])
            if not isinstance(info["collapsed_or_late_observations"], int):
                raise ValueError
            path = directory / f"{series}.csv"
            if sha256_file(path) != info["sha256"]:
                raise AlfredImportError(f"{series}: checksum mismatch; rerun import_alfred.py")
    except (OSError, ValueError, TypeError, KeyError):
        raise AlfredImportError("Missing, incomplete or invalid ALFRED manifest/files; rerun import_alfred.py") from None
    return manifest


def import_data(api_key, output_dir, observation_start, as_of, session=None):
    """Stage all eleven series before publishing a manifest-protected corpus.

    A failed download leaves any previous snapshot unchanged. During the short
    publish step the manifest is marked 'publishing', so a concurrent or
    interrupted build never believes mixed-generation files are complete.
    """
    if not api_key or not api_key.strip():
        raise AlfredImportError("Set FRED_API_KEY in your environment; get your own key at https://fred.stlouisfed.org/docs/api/api_key.html")
    start, cutoff = iso_date(observation_start), iso_date(as_of)
    if start > cutoff or cutoff > datetime.now(timezone.utc).date():
        raise AlfredImportError("Require observation-start <= as-of <= today's UTC date")
    output = Path(output_dir).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "status": "complete",
        "source": "ALFRED",
        "endpoint": API_URL,
        "output_type": 4,
        "observation_start": observation_start,
        "as_of": as_of,
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
        "availability_policy": "earliest archived row realtime_start; generator delays decisions by one calendar day",
        "series": {},
    }
    owns_session = session is None
    session = requests.Session() if owns_session else session
    try:
        with tempfile.TemporaryDirectory(prefix=".alfred-stage-", dir=output.parent) as stage:
            stage = Path(stage)
            for sid in SERIES_IDS:
                rows, missing = download_series(session, api_key, sid, observation_start, as_of)
                p = stage / f"{sid}.csv"
                with p.open("w", newline="", encoding="utf-8") as f:
                    writer = csv.writer(f)
                    writer.writerow(FIELDS)
                    writer.writerows(rows)
                manifest["series"][sid] = {**summarize(rows, missing), "sha256": sha256_file(p)}
            write_json_atomic(stage / MANIFEST_NAME, manifest)
            verify_bundle(stage)

            output.mkdir(parents=True, exist_ok=True)
            write_json_atomic(output / MANIFEST_NAME, {**manifest, "status": "publishing"})
            for sid in SERIES_IDS:
                os.replace(stage / f"{sid}.csv", output / f"{sid}.csv")
            os.replace(stage / MANIFEST_NAME, output / MANIFEST_NAME)
    finally:
        if owns_session:
            session.close()
    return verify_bundle(output)


def print_summary(manifest):
    print(f"ALFRED initial releases as of {manifest['as_of']} (archived dates, not revised history)")
    print(f"{'Series':<24} {'Rows':>7} {'First usable':>14} {'Last usable':>14} {'Collapsed/late':>15}")
    for sid in SERIES_IDS:
        info = manifest["series"][sid]
        print(f"{sid:<24} {info['observations']:>7} {info['first_usable_date']:>14} {info['last_usable_date']:>14} {info['collapsed_or_late_observations']:>15}")
    print("Use first/last usable dates to assess model warmup and gaps; this is not proof that a historical strategy has complete inputs.")


def main(argv=None):
    # requests' HTTP debug logging can include query strings with credentials;
    # do not enable it for this importer.
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--observation-start", default="2000-01-01", help="First observation date (include several years of warmup)")
    parser.add_argument("--as-of", default=datetime.now(timezone.utc).date().isoformat(), help="Last allowed archived release date")
    parser.add_argument("--check-only", action="store_true", help="Verify existing import and show coverage without an API key")
    args = parser.parse_args(argv)
    try:
        manifest = verify_bundle(args.output_dir) if args.check_only else import_data(
            os.environ.get("FRED_API_KEY"), args.output_dir, args.observation_start, args.as_of)
        print_summary(manifest)
        return 0
    except (AlfredImportError, OSError) as exc:
        print(f"ALFRED import failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

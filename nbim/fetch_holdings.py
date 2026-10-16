"""
Fetch and archive Norges Bank Investment Management (NBIM) equity holdings.

The Norwegian Government Pension Fund Global publishes its complete equity
portfolio twice a year (annually up to 2023).  This script downloads every
published snapshot, normalises it to UTF-8 CSV under ``nbim/cache/holdings/``
and reports what is available.

Source endpoint (public, no key):
    https://www.nbim.no/api/investments/v2/report/?assetType=eq&date=<YYYY-MM-DD>&fileType=csv

The raw export is UTF-16 (with BOM), semicolon separated, columns:
    Region; Country; Name; Industry; Market Value(NOK); Market Value(USD);
    Voting; Ownership; Incorporation Country

IMPORTANT: the source carries no ISIN and no ticker.  Mapping the company names
to tradeable Yahoo Finance symbols is a separate, verified step -- see
``build_ticker_map.py``.

Usage:
    python nbim/fetch_holdings.py            # probe + download everything missing
    python nbim/fetch_holdings.py --probe    # list which snapshots exist
"""

import argparse
import csv
import io
import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "cache" / "holdings"
INDEX = ROOT / "holdings_index.json"
API = ("https://www.nbim.no/api/investments/v2/report/"
       "?assetType=eq&date={date}&fileType=csv")
UA = "Mozilla/5.0 (compatible; etf-simulator-nbim-archive/1.0)"
FIRST_YEAR = 1998

# The fund reports at half-year granularity today, annually before 2024.
CANDIDATE_DAYS = ("06-30", "12-31")


def _get(url: str, timeout: int = 90) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def probe_dates(years=None, pause: float = 0.15):
    """Return the list of YYYY-MM-DD snapshot dates NBIM actually publishes."""
    years = years or range(FIRST_YEAR, time.gmtime().tm_year + 1)
    found = []
    for year in years:
        for md in CANDIDATE_DAYS:
            date = f"{year}-{md}"
            try:
                body = _get(API.format(date=date))
            except Exception as exc:  # noqa: BLE001 - network variance is expected
                print(f"  {date}: {type(exc).__name__}", file=sys.stderr)
                time.sleep(1.0)
                continue
            if body and len(body) > 5000:
                found.append(date)
            time.sleep(pause)
    return found


def normalise(path: Path) -> list:
    """Decode a UTF-16 NBIM export into plain dict rows."""
    text = path.read_bytes().decode("utf-16").lstrip("\ufeff")
    rows = []
    for raw in csv.DictReader(io.StringIO(text), delimiter=";"):
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items() if k}
        name = row.get("Name", "")
        if not name:
            continue
        try:
            usd = float(row["Market Value(USD)"].replace(",", ""))
        except (KeyError, ValueError):
            continue

        def pct(key):
            val = row.get(key, "").replace("%", "").replace(",", "").strip()
            try:
                return float(val)
            except ValueError:
                return 0.0

        rows.append({
            "name": name,
            "region": row.get("Region", ""),
            "country": row.get("Country", ""),
            "industry": row.get("Industry", ""),
            "usd_value": usd,
            "ownership_pct": pct("Ownership"),
            "voting_pct": pct("Voting"),
            "incorporation_country": row.get("Incorporation Country", ""),
        })
    rows.sort(key=lambda r: -r["usd_value"])
    return rows


def write_snapshot(date: str, rows: list) -> Path:
    """Write one normalised snapshot (UTF-8 CSV) for downstream steps."""
    RAW.mkdir(parents=True, exist_ok=True)
    out = RAW / f"eq_{date}.csv"
    total = sum(r["usd_value"] for r in rows) or 1.0
    with out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=[
            "name", "region", "country", "industry", "usd_value", "weight_pct",
            "ownership_pct", "voting_pct", "incorporation_country"])
        writer.writeheader()
        for r in rows:
            writer.writerow({**r, "weight_pct": round(r["usd_value"] / total * 100, 6)})
    return out


def main():
    ap = argparse.ArgumentParser(description="Archive NBIM equity holdings")
    ap.add_argument("--probe", action="store_true", help="only list available snapshots")
    ap.add_argument("--refresh", action="store_true", help="re-download existing files")
    args = ap.parse_args()

    dates = probe_dates()
    print(f"NBIM publishes {len(dates)} equity snapshots")
    if args.probe:
        for d in dates:
            print(" ", d)
        return

    RAW.mkdir(parents=True, exist_ok=True)
    index = {}
    for date in dates:
        dest = RAW / f"eq_{date}.csv"
        if dest.exists() and not args.refresh:
            index[date] = {"file": str(dest.relative_to(ROOT)), "rows": None}
            continue
        try:
            body = _get(API.format(date=date))
        except Exception as exc:  # noqa: BLE001
            print(f"  {date}: download failed ({exc})", file=sys.stderr)
            continue
        tmp = RAW / f".eq_{date}.raw"
        tmp.write_bytes(body)
        try:
            rows = normalise(tmp)
        finally:
            tmp.unlink(missing_ok=True)
        write_snapshot(date, rows)
        index[date] = {"file": str(dest.relative_to(ROOT)), "rows": len(rows)}
        print(f"  {date}: {len(rows)} positions")
        time.sleep(0.2)

    # fill in row counts for cached files
    for date, meta in index.items():
        if meta.get("rows") is None:
            meta["rows"] = len(normalise(RAW / f"eq_{date}.csv"))

    INDEX.write_text(json.dumps({
        "source": "Norges Bank Investment Management - all equity investments",
        "endpoint": API.format(date="YYYY-MM-DD"),
        "note": ("Published twice a year (annually before 2024). "
                 "Market values are the fund's position values, not company sizes."),
        "snapshots": dict(sorted(index.items())),
    }, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {INDEX}")


if __name__ == "__main__":
    main()

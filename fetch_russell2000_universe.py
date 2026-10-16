"""Fetch the Russell 2000 constituent list from the iShares IWM holdings CSV
and write it as a Python universe file compatible with universes.py."""
import csv as _csv
import io
import re
import sys
from pathlib import Path

import requests

OUT = Path(__file__).resolve().parent / "universes_russell2000.py"
CSV_URL = ("https://www.ishares.com/us/products/239710/"
           "ishares-russell-2000-etf/latest-holdings.csv")

s = requests.Session()
s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                "AppleWebKit/537.36 (KHTML, like Gecko) "
                                "Chrome/126.0 Safari/537.36"})
csv_text = s.get(CSV_URL, timeout=90).text
lines = csv_text.splitlines()
hdr_idx = next((i for i, ln in enumerate(lines) if "Ticker" in ln), None)
if hdr_idx is None:
    print("ERROR: unexpected response - no holdings table")
    sys.exit(1)
rows = list(_csv.DictReader(lines[hdr_idx:], skipinitialspace=True))
tickers = sorted(set(r["Ticker"].strip() for r in rows
                     if r.get("Ticker", "").strip() and
                     r["Ticker"].strip() != "-"))
print("holdings:", len(rows), "| unique tickers:", len(tickers))

out = ['"""Russell 2000 universe - constituent tickers from the iShares IWM '
       'holdings CSV (fetched %s)."""' % lines[1].strip(),
       "",
       "RUSSELL2000_TICKERS = ["]
for i in range(0, len(tickers), 10):
    out.append("    " + ", ".join('"%s"' % t for t in tickers[i:i+10]) + ",")
out.append("]")
OUT.write_text("\n".join(out) + "\n", encoding="utf-8")
print("wrote", OUT)

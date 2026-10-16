"""Compare the actual Blueshift run (2020-2026) with the expected engine.

Run: python blueshift/_compare_actual.py <run_dir>
"""

import csv
import sys
from pathlib import Path

import pandas as pd

run_dir = Path(sys.argv[1] if len(sys.argv) > 1 else
               r"C:\Users\rich\Downloads\7269c7aa-9857-4aef-a832-c53984bc552d")

# 1. Actual month-end holdings from positions.csv
pos = pd.read_csv(run_dir / "performance" / "positions.csv")
pos["date"] = pd.to_datetime(pos["date"], utc=True, errors="coerce")
pos = pos.dropna(subset=["date"])
pos = pos.set_index("date")

month_end_positions = {}
for ts, row in pos.iterrows():
    key = (ts.year, ts.month)
    if key not in month_end_positions:
        month_end_positions[key] = ts

# 2. Expected holdings
expected = {}
lines = Path("blueshift/expected_holdings.txt").read_text(encoding="utf-8").splitlines()
for line in lines:
    date_part = line.split(" | ")[0]
    expected[date_part] = line

# 3. Compare at month-ends
print("date       | match | actual-only (non-zero)                              | expected-only")
for (y, m), ts in sorted(month_end_positions.items()):
    dstr = ts.strftime("%Y-%m-%d")
    # find the expected entry for this month (may be a few days earlier)
    exp_key = None
    for k in expected:
        if k.startswith(f"{y:04d}-{m:02d}"):
            exp_key = k
            break
    if exp_key is None:
        continue
    row = pos.loc[ts]
    actual = {}
    for col in pos.columns:
        val = row[col]
        if pd.notna(val) and float(val) > 0:
            ticker = col.split(":")[1].split("[")[0]
            actual[ticker] = float(val)
    exp_line = expected[exp_key]
    exp_hold = {}
    for part in exp_line.split(" | ")[2].split(", "):
        t, w = part.rsplit(" ", 1)
        exp_hold[t] = float(w[:-1])
    a_set, e_set = set(actual), set(exp_hold)
    if a_set == e_set:
        status = "OK"
    else:
        status = "DIFF"
    only_a = sorted(a_set - e_set)[:6]
    only_e = sorted(e_set - a_set)[:6]
    if status == "DIFF" or dstr in ("2020-01-02", "2020-03-02", "2021-01-04", "2022-01-03", "2023-01-03", "2024-01-02", "2025-01-02", "2026-01-02"):
        print(f"{dstr} [{exp_key}] {status} | a-only={only_a} e-only={only_e}")

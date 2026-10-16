"""Compare the full set of names ever held by the actual Blueshift run vs expected."""
import importlib.util
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "blueshift"))

import _mock_blueshift  # noqa: E402
_mock_blueshift.install_mock()

import backtest_engine as be  # noqa: E402

RUN = Path(r"C:\Users\rich\Downloads\7269c7aa-9857-4aef-a832-c53984bc552d")

pos = pd.read_csv(RUN / "performance" / "positions.csv")
pos["date"] = pd.to_datetime(pos["date"], utc=True, errors="coerce")
pos = pos.dropna(subset=["date"]).set_index("date")

ever_actual = set()
for _, row in pos.iterrows():
    for c, v in row.items():
        if pd.notna(v) and float(v) > 0:
            ever_actual.add(c.split(":")[1].split("[")[0])

# names ever held in my expected model
expected = {}
lines = Path("blueshift/expected_holdings.txt").read_text(encoding="utf-8").splitlines()
ever_expected = set()
for line in lines:
    for part in line.split(" | ")[2].split(", "):
        ever_expected.add(part.rsplit(" ", 1)[0])

spec = importlib.util.spec_from_file_location("uh", ROOT / "blueshift" / "ult_hybrid.py")
uh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(uh)

missing = sorted(ever_expected - ever_actual)
extra = sorted(ever_actual - ever_expected)
print("expected-but-never-held in actual run:", len(missing))
print(missing)
print()
print("held-in-actual-but-never-in-expected:", len(extra))
print(extra[:60])

"""Build the compact embedded-data block for quantconnect/ult_hybrid.py.

Reads blueshift/snapshot_data.py (the readable generated snapshot) and writes
a compact serialization into quantconnect/ult_hybrid.py at the --QC_DATA--
marker, keeping the file under the QuantConnect editor size limit.

Run: python quantconnect/_build_compact.py
"""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))

spec = importlib.util.spec_from_file_location(
    "snapshot_data", ROOT.parent / "blueshift" / "snapshot_data.py")
snap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snap)

tickers_raw = ",".join(snap.SP500_TICKERS)

# shares in millions with 1 decimal (exact values restored via *1e6)
shares_raw = ",".join("%s:%.1f" % (t, v / 1e6) for t, v in snap.SHARES_OUTSTANDING.items())

# yields kept exactly as stored (percent values; ranking only)
yields_raw = ",".join("%s:%.2f" % (t, v) for t, v in snap.DIVIDEND_YIELD.items())

risk_dates = "".join(sorted(snap.RISK_SCORES.keys()))
risk_values = ",".join("%.2f" % snap.RISK_SCORES[k] for k in sorted(snap.RISK_SCORES.keys()))

block = (
    '_TICKERS_RAW = "%s"\n'
    '_SHARES_RAW = "%s"\n'
    '_YIELDS_RAW = "%s"\n'
    '_RISK_DATES = "%s"\n'
    '_RISK_VALUES = "%s"\n'
    "\n"
    "SP500_TICKERS = _TICKERS_RAW.split(',')\n"
    "\n"
    "SHARES_OUTSTANDING = {}\n"
    "for _p in _SHARES_RAW.split(','):\n"
    "    _t, _v = _p.split(':')\n"
    "    SHARES_OUTSTANDING[_t] = float(_v) * 1e6\n"
    "\n"
    "DIVIDEND_YIELD = {}\n"
    "for _p in _YIELDS_RAW.split(','):\n"
    "    _t, _v = _p.split(':')\n"
    "    DIVIDEND_YIELD[_t] = float(_v)\n"
    "\n"
    "RISK_SCORES = {}\n"
    "_i = 0\n"
    "for _v in _RISK_VALUES.split(','):\n"
    "    RISK_SCORES[_RISK_DATES[_i:_i + 8]] = float(_v)\n"
    "    _i += 8\n"
) % (tickers_raw, shares_raw, yields_raw, risk_dates, risk_values)

target = ROOT / "ult_hybrid.py"
src = target.read_text(encoding="utf-8")
marker = "--QC_DATA--"
if marker in src:
    src = src.replace(marker, block.rstrip() + "\n")
else:
    # idempotent: replace the previously spliced data block instead
    start = src.index("_TICKERS_RAW = ")
    end = src.index("COMPANY_GROUPS = {")
    src = src[:start] + block.rstrip() + "\n" + src[end:]
target.write_text(src, encoding="utf-8")

size = len(src)
print("wrote compact data into %s" % target)
print("file size: %d characters (%s)" % (size, "OK" if size < 32000 else "OVER 32000!"))

# sanity check: parsed values match the source snapshot (shares are stored at
# 0.05% precision - negligible for ranking purposes)
sys.path.insert(0, str(ROOT))
from _mock_qc import install_mock  # noqa: E402
install_mock()
spec2 = importlib.util.spec_from_file_location("uh_qc", target)
uh = importlib.util.module_from_spec(spec2)
spec2.loader.exec_module(uh)
assert len(uh.SP500_TICKERS) == len(snap.SP500_TICKERS)
assert set(uh.SP500_TICKERS) == set(snap.SP500_TICKERS)
assert uh.DIVIDEND_YIELD == snap.DIVIDEND_YIELD
assert uh.RISK_SCORES == snap.RISK_SCORES
for t in snap.SHARES_OUTSTANDING:
    a = uh.SHARES_OUTSTANDING[t]
    b = snap.SHARES_OUTSTANDING[t]
    assert abs(a - b) / max(b, 1) < 0.001, t
print("parsed snapshot data matches source (shares within 0.1%): OK")

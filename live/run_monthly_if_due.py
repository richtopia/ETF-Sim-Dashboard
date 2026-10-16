"""Scheduled entry point: run the monthly refresh + rebalance, but only on
the first trading day of the month (checked via the Alpaca calendar).

Daily scheduled wrapper: on other days it exits quietly in seconds.
"""

import subprocess
import sys
from datetime import date
from pathlib import Path

LIVE = Path(__file__).resolve().parent
sys.path.insert(0, str(LIVE))

import alpaca_paper as ap  # noqa: E402

ap.load_env()

try:
    broker = ap.AlpacaBroker(paper=True)
    due = broker.first_trading_day_of_month(date.today())
except Exception as exc:
    print("calendar check failed: %s - running anyway" % exc)
    due = True

if not due:
    print("%s is not the first trading day of the month - skipping" % date.today())
    sys.exit(0)

for script in ("refresh_data.py", "alpaca_paper.py"):
    print("=" * 60)
    print("running %s" % script)
    print("=" * 60)
    result = subprocess.run([sys.executable, str(LIVE / script)])
    if result.returncode:
        sys.exit(result.returncode)

# Email notification - only when something changed (exit 0 = changed,
# 2 = nothing changed, other = build error)
print("=" * 60)
print("building email notification")
print("=" * 60)
result = subprocess.run([sys.executable, str(LIVE / "ult_hybrid_email.py")])
if result.returncode == 2:
    print("no changes detected - no email needed")
elif result.returncode == 0:
    print("=" * 60)
    print("sending email notification")
    print("=" * 60)
    result = subprocess.run(
        [sys.executable, str(LIVE / "send_ult_hybrid_email.py")])
    if result.returncode:
        print("email send failed (exit %d) - retry with live/run_email.bat"
              % result.returncode)
else:
    sys.exit(result.returncode)

print("monthly refresh + rebalance complete")

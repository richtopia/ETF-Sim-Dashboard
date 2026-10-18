#!/bin/sh
# Navigate to the simulator directory on the Asustor NAS
cd /volume1/Docker/ETF_Simulator || exit 1

# Run Python inside a temporary container to execute the data update scripts.
# The dividend/split audit runs LAST: it needs the price cache the backtest
# writes, and a breach must fail the run so it surfaces in cron.log rather than
# being printed and forgotten.  It samples roughly 4% of the universe - read the
# caveat in backtrader/_check_adjustments.py before treating a PASS as proof.
docker run --rm \
  -v /volume1/Docker/ETF_Simulator:/app \
  -w /app \
  python:3.10-slim \
  sh -c "pip install --no-cache-dir -r requirements.txt && python generate_risk_kpi.py && python run_backtest.py && python backtrader/_check_adjustments.py"

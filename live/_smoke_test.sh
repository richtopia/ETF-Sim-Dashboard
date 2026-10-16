#!/bin/sh
# Smoke test for the Ult-Hybrid cron container.
set -e
echo "--- crontab ---"
crontab -l || true
echo "--- imports ---"
python -c "import alpaca, backtrader, pandas, yfinance, requests, lxml; print('imports OK')"
echo "--- wrapper (should skip mid-month) ---"
python /app/live/run_monthly_if_due.py
echo "--- reconcile (no targets yet) ---"
python /app/live/alpaca_paper.py --reconcile
echo "SMOKE TEST DONE"

#!/bin/sh
# Entrypoint: install the cron jobs and run cron in the foreground.
# The monthly wrapper checks the Alpaca market calendar itself and only
# refreshes/rebalances on the first trading day of the month.

set -e

mkdir -p /app/live/logs

CRONTAB=/etc/crontab-ult-hybrid
cat > "$CRONTAB" <<EOF
CRON_TZ=America/New_York
30 8 * * * cd /app && /usr/local/bin/python /app/live/run_monthly_if_due.py >> /app/live/logs/scheduled_task.log 2>&1
30 10 * * * cd /app && /usr/local/bin/python /app/live/alpaca_paper.py --reconcile >> /app/live/logs/reconcile_task.log 2>&1
EOF

crontab "$CRONTAB"
echo "Ult-Hybrid cron installed:"
crontab -l

exec cron -f -L 2

#!/bin/sh
# Entrypoint for the SPY 0DTE Momentum cron container.
# Runs every 5 minutes Mon-Fri; the wrapper self-schedules entry / manage /
# time-stop based on the current time and saved state.

set -e

mkdir -p /app/live/logs

CRONTAB=/etc/crontab-0dte
cat > "$CRONTAB" <<EOF
CRON_TZ=America/New_York
*/5 9-16 * * 1-5 cd /app && /usr/local/bin/python /app/live/run_0dte_if_due.py >> /app/live/logs/0dte_scheduled.log 2>&1
5 16 * * 1-5 cd /app && /usr/local/bin/python /app/live/alpaca_0dte.py --status >> /app/live/logs/0dte_scheduled.log 2>&1
EOF

crontab "$CRONTAB"
echo "SPY 0DTE cron installed:"
crontab -l

exec cron -f -L 2

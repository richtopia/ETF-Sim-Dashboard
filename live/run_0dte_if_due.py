"""Scheduled entry point for the SPY 0DTE Momentum strategy.

Run Mon-Fri every 5 minutes (09:55-16:10 America/New_York); the wrapper
decides what to do based on the current time and the saved state:

    10:00-10:06 ET  -> place today's entry (if none yet, else manage)
    10:00-close-20m -> manage position (take profit / stop loss)
    close-20m+      -> hard time-stop close
    otherwise       -> exit quietly in seconds

Usage (cron):
    */5 9-16 * * 1-5 cd /app && /usr/local/bin/python /app/live/run_0dte_if_due.py >> /app/live/logs/0dte_scheduled.log 2>&1
"""

import subprocess
import sys
from datetime import time as dtime
from pathlib import Path

LIVE = Path(__file__).resolve().parent
sys.path.insert(0, str(LIVE))

import alpaca_0dte as a0  # noqa: E402

ENTRY_OPEN = dtime(10, 0)
ENTRY_CLOSE = dtime(10, 6)


def run(script, *args):
    cmd = [sys.executable, str(LIVE / script)] + list(args)
    result = subprocess.run(cmd)
    if result.returncode:
        sys.exit(result.returncode)


def main():
    a0.load_env()
    today = a0.date.today()

    if today.weekday() >= 5:
        print("%s is a weekend - skipping" % today)
        return

    broker = a0.Alpaca0DTEBroker(paper=True)
    session_close = broker.session_close_et(today)
    if session_close is None:
        print("%s is not a trading day - skipping" % today)
        return

    now = a0.now_et()
    hard_stop = a0.hard_stop_et(session_close)
    t = now.time()
    state = a0.load_state()

    print("[%s] 0DTE scheduler: t=%s close=%s state=%s"
          % (today, now.strftime("%H:%M"),
             session_close.strftime("%H:%M"),
             state and state.get("symbol") or "none"))

    if state and state.get("date") != today.isoformat():
        a0.log("stale state from %s - clearing" % state.get("date"))
        a0.clear_state("stale state at start of day")

    if t >= ENTRY_OPEN and t <= ENTRY_CLOSE:
        run("alpaca_0dte.py", "--entry")
        return

    if state and t > ENTRY_OPEN and now < hard_stop:
        run("alpaca_0dte.py", "--manage")
        return

    if state and now >= hard_stop:
        run("alpaca_0dte.py", "--manage")
        return

    if now.time() > dtime(16, 0):
        run("alpaca_0dte.py", "--status")
        return

    # no 0DTE position open -> keep idle cash working in SGOV (T-bill ETF)
    if dtime(9, 30) <= t <= dtime(15, 59):
        run("alpaca_0dte.py", "--park")
        return

    print("nothing due at this time - exiting")


if __name__ == "__main__":
    main()

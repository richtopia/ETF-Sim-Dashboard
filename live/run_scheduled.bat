@echo off
setlocal
set PYTHON=C:\Users\rich\AppData\Local\Programs\Python\Python312\python.exe
pushd "\\richstor\Docker\ETF_Simulator"
echo === Ult-Hybrid scheduled check %date% %time% === >> live\logs\scheduled_task.log
"%PYTHON%" live\run_monthly_if_due.py >> live\logs\scheduled_task.log 2>&1
echo === done %date% %time% === >> live\logs\scheduled_task.log
popd

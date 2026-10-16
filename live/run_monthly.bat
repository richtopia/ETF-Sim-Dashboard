@echo off
setlocal
set PYTHON=C:\Users\rich\AppData\Local\Programs\Python\Python312\python.exe
pushd "\\richstor\Docker\ETF_Simulator"
echo === Ult-Hybrid monthly refresh + rebalance %date% %time% === >> live\logs\monthly_task.log
"%PYTHON%" live\refresh_data.py >> live\logs\monthly_task.log 2>&1
"%PYTHON%" live\alpaca_paper.py >> live\logs\monthly_task.log 2>&1
rem Build the notification content if holdings/risk changed (send via run_email.bat)
"%PYTHON%" live\ult_hybrid_email.py >> live\logs\monthly_task.log 2>&1
echo === done %date% %time% === >> live\logs\monthly_task.log
popd

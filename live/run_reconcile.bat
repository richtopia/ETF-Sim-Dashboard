@echo off
setlocal
set PYTHON=C:\Users\rich\AppData\Local\Programs\Python\Python312\python.exe
pushd "\\richstor\Docker\ETF_Simulator"
echo === Ult-Hybrid reconcile %date% %time% === >> live\logs\reconcile_task.log
"%PYTHON%" live\alpaca_paper.py --reconcile >> live\logs\reconcile_task.log 2>&1
echo === done %date% %time% === >> live\logs\reconcile_task.log
popd

@echo off
setlocal
set PYTHON=C:\Users\rich\AppData\Local\Programs\Python\Python312\python.exe
pushd "\\richstor\Docker\ETF_Simulator"

rem Build the email content (exit 2 = nothing changed -> no email)
"%PYTHON%" live\ult_hybrid_email.py %*
if errorlevel 2 (
    echo No changes detected - no email sent.
    popd
    exit /b 0
)
if errorlevel 1 (
    echo Email build failed.
    popd
    exit /b 1
)

rem Send via Gmail SMTP. Password comes from EMAIL_APP_PASS in live\.env
rem (or the interactive PowerShell prompt with send_ult_hybrid_email.ps1)
"%PYTHON%" live\send_ult_hybrid_email.py
popd

# send_ult_hybrid_email.ps1
#
# Sends the Ult-Hybrid notification built by live/ult_hybrid_email.py to
# richtopia@gmail.com via Gmail SMTP. Credentials are NEVER stored:
#   - EMAIL_APP_PASS env var (set per-run, e.g. for scheduled tasks), or
#   - interactive prompt (default)
#
# Gmail requires an App Password (Google account -> Security -> App
# passwords, with 2FA enabled). The From address must be the account that
# owns the app password.
#
# Run:  powershell -ExecutionPolicy Bypass -File live\send_ult_hybrid_email.ps1
# (or simply run live\run_email.bat, which builds the content first)

param(
    [string]$From = "richtopia@gmail.com",
    [string]$To = "richtopia@gmail.com",
    [string]$SmtpServer = "smtp.gmail.com",
    [int]$Port = 587
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$logDir = Join-Path $PSScriptRoot "logs"
$subjectFile = Join-Path $logDir "ult_hybrid_email_subject.txt"
$htmlFile = Join-Path $logDir "ult_hybrid_email.html"

if (-not (Test-Path $htmlFile)) {
    throw "No email content found ($htmlFile). Run: python live\ult_hybrid_email.py"
}
$subject = (Get-Content $subjectFile -Raw -ErrorAction SilentlyContinue).Trim()
if (-not $subject) { $subject = "Ult-Hybrid Update" }
$body = Get-Content $htmlFile -Raw

$pass = $env:EMAIL_APP_PASS
if ($pass) {
    $cred = New-Object System.Management.Automation.PSCredential(
        $From, (ConvertTo-SecureString $pass -AsPlainText -Force))
} else {
    Write-Host "Gmail app password for $From (entered value is not stored):" -ForegroundColor Yellow
    $secure = Read-Host "App password" -AsSecureString
    $cred = New-Object System.Management.Automation.PSCredential($From, $secure)
}

Send-MailMessage -From $From -To $To -Subject $subject -Body $body `
    -BodyAsHtml -SmtpServer $SmtpServer -Port $Port -UseSsl -Credential $cred

Write-Host "Email sent to $To ($subject)" -ForegroundColor Green

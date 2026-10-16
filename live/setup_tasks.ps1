# Register the Ult-Hybrid paper-trading scheduled tasks (re-runnable).
#
#   UltHybrid-Rebalance : daily at 08:30 - refresh + rebalance, but only acts
#                         on the first trading day of the month (the wrapper
#                         checks the market calendar itself)
#   UltHybrid-Reconcile : daily at 10:30 - verify fills vs saved targets
#
# Run:  powershell -ExecutionPolicy Bypass -File live\setup_tasks.ps1

$ErrorActionPreference = "Stop"
$User = "$env:USERDOMAIN\$env:USERNAME"
$ScheduledBat = "\\richstor\Docker\ETF_Simulator\live\run_scheduled.bat"
$ReconcileBat = "\\richstor\Docker\ETF_Simulator\live\run_reconcile.bat"
$TmpDir = "$env:TEMP\ult_hybrid_tasks"
New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null

function New-TaskFromXml($name, $description, $batPath, $startTime) {
    $xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>$description</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>$startTime</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$User</UserId>
      <LogonType>InteractiveToken</LogonType>
    </Principal>
  </Principals>
  <Settings>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT3H</ExecutionTimeLimit>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>cmd.exe</Command>
      <Arguments>/c call "$batPath"</Arguments>
    </Exec>
  </Actions>
</Task>
"@

    $xmlFile = Join-Path $TmpDir ($name + ".xml")
    $xml | Out-File -FilePath $xmlFile -Encoding Unicode
    & schtasks /create /tn $name /xml $xmlFile /f
    if ($LASTEXITCODE -ne 0) {
        throw "schtasks failed for $name"
    }
    Write-Host "registered: $name"
}

New-TaskFromXml "UltHybrid-Rebalance" `
    "Ult-Hybrid paper: daily check at 08:30 - refresh inputs and place the monthly rebalance orders on the first trading day of the month (Alpaca paper)." `
    $ScheduledBat "2026-08-11T08:30:00"

New-TaskFromXml "UltHybrid-Reconcile" `
    "Ult-Hybrid paper: daily at 10:30 - reconcile positions vs saved targets." `
    $ReconcileBat "2026-08-11T10:30:00"

Remove-Item $TmpDir -Recurse -Force
Get-ScheduledTask -TaskName "UltHybrid-*" |
    Select-Object TaskName, State |
    Format-Table -AutoSize

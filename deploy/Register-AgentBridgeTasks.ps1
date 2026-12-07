#Requires -Version 5.1
<#
.SYNOPSIS
  Register Windows Scheduled Tasks: start bridge at logon + watchdog every 2 min.

.DESCRIPTION
  Current-user tasks (no admin required). Idempotent - removes prior tasks
  with the same names then re-creates.

  Tasks:
    AgentBridge-Serve  - ONLOGON, runs Start-AgentBridge.ps1
    AgentBridge-Watch  - every 2 minutes, runs Watch-AgentBridge.ps1
#>
[CmdletBinding()]
param(
    [string]$ProjectRoot = "",
    [int]$WatchMinutes = 2,
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"

if (-not $ProjectRoot) {
    $ProjectRoot = Split-Path $PSScriptRoot -Parent
}
$ProjectRoot = (Resolve-Path $ProjectRoot).Path
$startPs1 = Join-Path $ProjectRoot "deploy\Start-AgentBridge.ps1"
$watchPs1 = Join-Path $ProjectRoot "deploy\Watch-AgentBridge.ps1"

foreach ($p in @($startPs1, $watchPs1)) {
    if (-not (Test-Path $p)) { throw "Missing $p" }
}

$serveName = "AgentBridge-Serve"
$watchName = "AgentBridge-Watch"

function Remove-TaskIfExists([string]$Name) {
    $existing = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
    if ($existing) {
        Unregister-ScheduledTask -TaskName $Name -Confirm:$false
        Write-Host "Removed task: $Name"
    }
}

Remove-TaskIfExists $serveName
Remove-TaskIfExists $watchName

if ($Unregister) {
    Write-Host "Unregistered Agent-Bridge tasks."
    return
}

$pwshCmd = Get-Command pwsh -ErrorAction SilentlyContinue
if (-not $pwshCmd) { $pwshCmd = Get-Command powershell -ErrorAction SilentlyContinue }
if (-not $pwshCmd) { throw "No pwsh/powershell on PATH" }
$pwsh = $pwshCmd.Source

# --- Serve at logon ---
$serveArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$startPs1`" -ProjectRoot `"$ProjectRoot`""
$serveAction = New-ScheduledTaskAction -Execute $pwsh -Argument $serveArgs -WorkingDirectory $ProjectRoot
$serveTrigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$serveSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Days 3650)

$servePrincipal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $serveName -Action $serveAction -Trigger $serveTrigger `
    -Settings $serveSettings -Principal $servePrincipal -Force | Out-Null
Write-Host "Registered: $serveName (At logon)"

# --- Watch every N minutes ---
$watchArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$watchPs1`" -ProjectRoot `"$ProjectRoot`""
$watchAction = New-ScheduledTaskAction -Execute $pwsh -Argument $watchArgs -WorkingDirectory $ProjectRoot
# Repeat for a long duration (1 year rolling)
$watchTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $WatchMinutes) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$watchSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -WakeToRun `
    -MultipleInstances IgnoreNew
$watchPrincipal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $watchName -Action $watchAction -Trigger $watchTrigger `
    -Settings $watchSettings -Principal $watchPrincipal -Force | Out-Null
Write-Host "Registered: $watchName (every $WatchMinutes min)"

# Kick serve + one watch now
Write-Host "Starting serve task once..."
Start-ScheduledTask -TaskName $serveName
Start-Sleep -Seconds 3
Write-Host "Running one watchdog pass..."
Start-ScheduledTask -TaskName $watchName

Write-Host ""
Write-Host "Done. Check:"
Write-Host "  logs\bridge-status.json"
Write-Host "  http://127.0.0.1:8765/health"
Write-Host "  Get-ScheduledTask AgentBridge-*"

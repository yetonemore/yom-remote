#Requires -Version 5.1
<#
.SYNOPSIS
  Start Agent-Bridge web server with User env (PATH, OpenRouter/Goose secrets).

.DESCRIPTION
  Loads HKCU Environment into the process, ensures ~/.local/bin is on PATH
  (goose), then runs agent-bridge serve - or **both** (web + Telegram) when
  -Both is set **or** BRIDGE_TG_BOT_TOKEN + BRIDGE_TG_ALLOWED_CHAT_IDS are set
  (User env and/or project .env).

  Blocks until the server exits (correct for Scheduled Task AgentBridge-Serve).
  Watchdog launches this via Start-Process so it does not block the watch tick.

  PS 5.1 compatible - no *>> (PowerShell 7+ only). That bug made Windows
  PowerShell restarts fail silently.
#>
[CmdletBinding()]
param(
    [switch]$Both,
    [string]$ProjectRoot = ""
)

$ErrorActionPreference = "Stop"

if (-not $ProjectRoot) {
    $ProjectRoot = Split-Path $PSScriptRoot -Parent
}
$ProjectRoot = (Resolve-Path $ProjectRoot).Path
Set-Location $ProjectRoot

$logDir = Join-Path $ProjectRoot "logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir | Out-Null }
$combined = Join-Path $logDir "serve-combined.log"

function Get-UserEnv([string]$Name) {
    [Environment]::GetEnvironmentVariable($Name, "User")
}

function Write-ServeLog([string]$Message) {
    Add-Content -Path $combined -Value "$(Get-Date -Format o) $Message" -ErrorAction SilentlyContinue
}

function Get-DotEnvValue([string]$Key) {
    $envFile = Join-Path $ProjectRoot ".env"
    if (-not (Test-Path $envFile)) { return $null }
    foreach ($line in Get-Content $envFile -ErrorAction SilentlyContinue) {
        $t = $line.Trim()
        if (-not $t -or $t.StartsWith("#")) { continue }
        $eq = $t.IndexOf("=")
        if ($eq -lt 1) { continue }
        $k = $t.Substring(0, $eq).Trim()
        if ($k -ne $Key) { continue }
        $val = $t.Substring($eq + 1).Trim()
        if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
            $val = $val.Substring(1, $val.Length - 2)
        }
        return $val
    }
    return $null
}

foreach ($name in @(
        "OPENROUTER_API_KEY", "GOOSE_PROVIDER", "GOOSE_MODEL", "GOOSE_MODE",
        "GOOSE_DISABLE_KEYRING", "BRIDGE_AUTH_TOKEN", "BRIDGE_TG_BOT_TOKEN",
        "BRIDGE_TG_ALLOWED_CHAT_IDS"
    )) {
    $v = Get-UserEnv $name
    if (-not $v) { $v = Get-DotEnvValue $name }
    if ($v) { Set-Item -Path "Env:$name" -Value $v }
}

$userPath = Get-UserEnv "Path"
$machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
$localBin = Join-Path $env:USERPROFILE ".local\bin"
$env:Path = (@($localBin, $userPath, $machinePath, $env:Path) | Where-Object { $_ }) -join ";"

$exe = Join-Path $ProjectRoot ".venv\Scripts\agent-bridge.exe"
if (-not (Test-Path $exe)) {
    Write-ServeLog "FATAL: missing $exe"
    throw "missing $exe"
}

try {
    $conns = @(Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue)
    if ($conns.Count -gt 0) {
        Write-ServeLog "Start skipped - port 8765 already listening (PID $($conns[0].OwningProcess))"
        exit 0
    }
} catch {
    # fall through
}

$tgToken = $env:BRIDGE_TG_BOT_TOKEN
$tgAllow = $env:BRIDGE_TG_ALLOWED_CHAT_IDS
$tgReady = -not [string]::IsNullOrWhiteSpace($tgToken) -and -not [string]::IsNullOrWhiteSpace($tgAllow)
$mode = if ($Both -or $tgReady) { "both" } else { "serve" }
Write-ServeLog "Starting agent-bridge $mode from $ProjectRoot (host=$env:COMPUTERNAME; tg=$tgReady)"

function Get-KilledBy([int]$ForPid) {
    # Consume logs/kill-intent.json when it names this pid and is under 60s old.
    if ($ForPid -le 0) { return "killed_by=unknown" }
    $py = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $py)) { return "killed_by=unknown" }
    try {
        $out = & $py -m agent_bridge.restartctl take-kill --logs-dir $logDir --pid $ForPid
        if ($LASTEXITCODE -eq 0) {
            $text = (($out | Out-String).Trim())
            if ($text) { return $text }
        }
    } catch {
        return "killed_by=unknown"
    }
    return "killed_by=unknown"
}

# PS 5.1-safe: append stdout+stderr via cmd redirection (works in Windows PowerShell + pwsh).
# Start via ProcessStartInfo so the exit line can name the pid the watchdog killed.
$cmdLine = "`"$exe`" $mode >> `"$combined`" 2>&1"
$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = "cmd.exe"
# /s keeps the quoted exe path intact when the project folder contains spaces.
$psi.Arguments = "/s /c `"$cmdLine`""
$psi.WorkingDirectory = $ProjectRoot
$psi.UseShellExecute = $false
$cmdProc = New-Object System.Diagnostics.Process
$cmdProc.StartInfo = $psi
[void]$cmdProc.Start()
$bridgePid = 0
$watchUntil = (Get-Date).AddSeconds(20)
while (-not $cmdProc.HasExited -and $bridgePid -le 0 -and (Get-Date) -lt $watchUntil) {
    try {
        $kids = @(Get-CimInstance Win32_Process -Filter ("ParentProcessId=" + $cmdProc.Id) -ErrorAction SilentlyContinue)
        foreach ($kid in $kids) {
            $name = [string]$kid.Name
            if ($name -eq "agent-bridge.exe" -or $name -eq "python.exe" -or $name -eq "pythonw.exe") {
                $bridgePid = [int]$kid.ProcessId
                break
            }
        }
    } catch {
        $bridgePid = 0
    }
    if ($bridgePid -le 0) { Start-Sleep -Milliseconds 200 }
}
$cmdProc.WaitForExit()
$exit = $cmdProc.ExitCode
if ($null -eq $exit) { $exit = 1 }
$attr = "killed_by=unknown"
if ($bridgePid -gt 0) { $attr = Get-KilledBy -ForPid $bridgePid }
if ($attr -eq "killed_by=unknown") { $attr = Get-KilledBy -ForPid ([int]$cmdProc.Id) }
Write-ServeLog "agent-bridge exited code=$exit $attr"
exit $exit

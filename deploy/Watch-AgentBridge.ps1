#Requires -Version 5.1
<#
.SYNOPSIS
  Health watchdog: probe /health, auto-restart, write agent-readable status + alerts.

.DESCRIPTION
  Intended for a Scheduled Task every 1-2 minutes. On failure:
    - restarts via Start-AgentBridge.ps1
    - writes logs/ALERT-bridge.md (agents check this)
    - updates logs/bridge-status.json (always)

  On recovery: clears ALERT (renames to ALERT-bridge.cleared.md) and logs recovery.

  BL-067 requested restart: a predefined bridge action writes
  logs/restart-request.json (via agent_bridge.restartctl) and returns while
  the bridge is still up. This watchdog consumes the marker (consume-once +
  age guard, enforced by restartctl) and recycles the bridge through the same
  stop/start path as crash recovery - logged as a REQUESTED restart, never as
  a crash, and without raising ALERT-bridge.md when the recycle succeeds.

  BL-187: the stop targets the launcher tree (cmd.exe / agent-bridge.exe),
  not only the PID that owns the port. "RESTARTED" is logged only when
  restartctl verdict says the listen PID changed and /health answered.
  Otherwise the tick logs RESTART FAILED, writes ALERT-bridge.md, and
  rewrites the marker for a bounded backoff retry (one try per tick).

  No secrets in status/alert files.
#>
[CmdletBinding()]
param(
    [string]$ProjectRoot = "",
    [string]$HealthUrl = "http://127.0.0.1:8765/health",
    [int]$Port = 8765,
    [int]$HttpTimeoutSec = 5,
    [switch]$NoRestart
)

$ErrorActionPreference = "Continue"

if (-not $ProjectRoot) {
    $ProjectRoot = Split-Path $PSScriptRoot -Parent
}
$ProjectRoot = (Resolve-Path $ProjectRoot).Path
$logDir = Join-Path $ProjectRoot "logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir | Out-Null }

$statusPath = Join-Path $logDir "bridge-status.json"
$alertPath = Join-Path $logDir "ALERT-bridge.md"
$alertCleared = Join-Path $logDir "ALERT-bridge.cleared.md"
$watchLog = Join-Path $logDir "watchdog.log"
$script:WatchdogSnapWritten = $false
$startScript = Join-Path $PSScriptRoot "Start-AgentBridge.ps1"

function Write-WatchLog([string]$Message) {
    $line = "$(Get-Date -Format o) $Message"
    Add-Content -Path $watchLog -Value $line -ErrorAction SilentlyContinue
}

function Write-Status([hashtable]$Obj) {
    $Obj.checked_at = (Get-Date).ToUniversalTime().ToString("o")
    $Obj.project_root = $ProjectRoot
    $Obj.health_url = $HealthUrl
    $json = $Obj | ConvertTo-Json -Depth 6
    Set-Content -Path $statusPath -Value $json -Encoding UTF8
}

function Test-BridgeHealth {
    $result = @{
        ok            = $false
        listening     = $false
        http_ok       = $false
        db_ok         = $null
        listen_pids   = @()
        error         = $null
        body          = $null
    }
    try {
        $conns = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
        if ($conns.Count -gt 0) {
            $result.listening = $true
            $result.listen_pids = @($conns | ForEach-Object { $_.OwningProcess } | Select-Object -Unique)
        }
    } catch {
        $result.error = "port_check: $($_.Exception.Message)"
    }

    try {
        $resp = Invoke-WebRequest -Uri $HealthUrl -UseBasicParsing -TimeoutSec $HttpTimeoutSec
        $result.http_ok = ($resp.StatusCode -eq 200)
        $result.body = $resp.Content
        try {
            $j = $resp.Content | ConvertFrom-Json
            $result.db_ok = [bool]$j.db_ok
            $result.ok = [bool]$j.ok -and $result.db_ok
        } catch {
            $result.ok = $result.http_ok
            $result.error = "json_parse: $($_.Exception.Message)"
        }
    } catch {
        $result.http_ok = $false
        $result.ok = $false
        if (-not $result.error) { $result.error = "http: $($_.Exception.Message)" }
        else { $result.error += "; http: $($_.Exception.Message)" }
    }
    return $result
}

function Write-Alert([string]$Reason, $Health) {
    $pids = if ($Health.listen_pids) { ($Health.listen_pids -join ", ") } else { "none" }
    $body = @"
# ALERT - Agent-Bridge down or unhealthy

**Machine:** $env:COMPUTERNAME  
**When (UTC):** $((Get-Date).ToUniversalTime().ToString("o"))  
**Project:** ``$ProjectRoot``  
**Health URL:** $HealthUrl  

## Problem

$Reason

## Probe

| Field | Value |
|-------|-------|
| listening | $($Health.listening) |
| listen_pids | $pids |
| http_ok | $($Health.http_ok) |
| db_ok | $($Health.db_ok) |
| error | $($Health.error) |

## What agents should do

1. Read ``logs/bridge-status.json`` and ``logs/watchdog.log``.
2. Run / inspect Scheduled Tasks: **AgentBridge-Serve**, **AgentBridge-Watch**.
3. Start: ``deploy\Start-AgentBridge.ps1`` (loads User env - OpenRouter/Goose PATH).
4. Confirm ``http://127.0.0.1:8765/health`` returns ``{"ok":true,"db_ok":true}``.
5. Fix root cause (crash, port conflict, missing .venv, dead process, bad env).
6. When healthy, this file is renamed to ``ALERT-bridge.cleared.md`` by the watchdog.

**Do not** commit secrets. Status/alert files are local only.
"@
    Set-Content -Path $alertPath -Value $body -Encoding UTF8
}

function Clear-AlertIfPresent {
    if (Test-Path $alertPath) {
        if (Test-Path $alertCleared) { Remove-Item $alertCleared -Force -ErrorAction SilentlyContinue }
        Move-Item -Path $alertPath -Destination $alertCleared -Force
        Write-WatchLog "ALERT cleared (bridge healthy)"
    }
}

function Get-ShellForStart {
    # Prefer pwsh (7+); fall back to Windows PowerShell. Start script is PS 5.1-safe.
    $pwshCmd = Get-Command pwsh -ErrorAction SilentlyContinue
    if ($pwshCmd) { return $pwshCmd.Source }
    $psCmd = Get-Command powershell -ErrorAction SilentlyContinue
    if ($psCmd) { return $psCmd.Source }
    return $null
}

function Invoke-StartScript {
    $shell = Get-ShellForStart
    if (-not $shell) { throw "No pwsh/powershell found to start bridge" }
    $psArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$startScript`" -ProjectRoot `"$ProjectRoot`""
    Start-Process -FilePath $shell -ArgumentList $psArgs -WorkingDirectory $ProjectRoot -WindowStyle Hidden | Out-Null
}

function Get-ListenPids {
    try {
        $conns = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
        return @($conns | ForEach-Object { [int]$_.OwningProcess } | Where-Object { $_ -gt 0 } | Select-Object -Unique)
    } catch {
        return @()
    }
}

function Get-BridgeAncestorChain([int]$ListenPid) {
    # Leaf first. Win32_Process parent walk. Stops after a short chain so a
    # parent cycle cannot hang the watchdog tick.
    $chain = @()
    $current = $ListenPid
    $guard = 0
    while ($current -gt 0 -and $guard -lt 15) {
        $proc = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$current" -ErrorAction SilentlyContinue
        if (-not $proc) { break }
        $chain += [pscustomobject]@{
            pid     = [int]$proc.ProcessId
            name    = [string]$proc.Name
            cmdline = [string]$proc.CommandLine
        }
        $parent = [int]$proc.ParentProcessId
        if ($parent -le 0 -or $parent -eq $current) { break }
        $current = $parent
        $guard++
    }
    # Emit the process objects. Do not wrap them in an extra array: the
    # caller collects with @() and a second wrap becomes nested JSON.
    return $chain
}

function ConvertTo-FlatChainJson($Chain) {
    # A wrapped return plus @() around the chain makes ConvertTo-Json write
    # a nested list. tree-root then crashes and the kill falls back to the
    # listen PID. Always write one flat JSON array of objects.
    $items = @($Chain)
    if ($items.Count -eq 1 -and $null -ne $items[0] -and $items[0] -is [System.Array]) {
        $items = @($items[0])
    }
    $rows = New-Object System.Collections.Generic.List[object]
    foreach ($row in $items) {
        if ($null -eq $row) { continue }
        if ($row -is [System.Array]) { continue }
        $procId = 0
        $procName = ""
        $cmd = ""
        try { $procId = [int]$row.pid } catch { $procId = 0 }
        try { $procName = [string]$row.name } catch { $procName = "" }
        try { $cmd = [string]$row.cmdline } catch { $cmd = "" }
        [void]$rows.Add([pscustomobject]@{
            pid     = $procId
            name    = $procName
            cmdline = $cmd
        })
    }
    if ($rows.Count -eq 0) { return "[]" }
    $json = ConvertTo-Json -InputObject $rows.ToArray() -Compress -Depth 4
    if ($json -and -not $json.TrimStart().StartsWith("[")) {
        return "[$json]"
    }
    return $json
}

function Get-BridgeTreeRootPid([int]$ListenPid) {
    # restartctl owns the "which PID is the launcher" decision (tested).
    # PS 5.1 pipes native stdin as UTF-16, so the chain goes through a file.
    if ($ListenPid -le 4) { return $ListenPid }
    $py = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    $chain = @(Get-BridgeAncestorChain -ListenPid $ListenPid)
    if (-not $chain -or -not (Test-Path $py)) {
        Write-WatchLog "bridge tree-root fallback to listen PID $ListenPid"
        return $ListenPid
    }
    $tmp = Join-Path $logDir ".restart-chain.json"
    $errFile = $null
    try {
        $json = ConvertTo-FlatChainJson $chain
        $utf8 = New-Object System.Text.UTF8Encoding $false
        [System.IO.File]::WriteAllText($tmp, $json, $utf8)
        $errFile = Join-Path $logDir ".restart-chain.err"
        $out = & $py -m agent_bridge.restartctl tree-root --chain-file $tmp 2>$errFile
        $code = $LASTEXITCODE
        if (Test-Path $errFile) {
            $errText = [System.IO.File]::ReadAllText($errFile)
            if ($errText -and $errText.Trim()) {
                Write-WatchLog "restartctl tree-root stderr: $($errText.Trim())"
            }
        }
        if ($code -eq 0) {
            $root = 0
            [void][int]::TryParse((($out | Out-String).Trim()), [ref]$root)
            if ($root -gt 4) { return $root }
        }
        Write-WatchLog "bridge tree-root lookup failed for PID $ListenPid - using listen PID"
    } catch {
        Write-WatchLog "bridge tree-root lookup failed: $($_.Exception.Message)"
    } finally {
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
        if ($errFile) { Remove-Item $errFile -Force -ErrorAction SilentlyContinue }
    }
    return $ListenPid
}

function Remove-OldWatchdogSnaps {
    # Keep the newest 50 watchdog-snap-*.txt. Same bound as loop-lag logs.
    $py = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (Test-Path $py) {
        & $py -m agent_bridge.restartctl prune-snaps --logs-dir $logDir --keep 50
        if ($LASTEXITCODE -eq 0) { return }
    }
    $snaps = @(Get-ChildItem -Path $logDir -Filter "watchdog-snap-*.txt" -ErrorAction SilentlyContinue)
    if ($snaps.Count -le 50) { return }
    $ordered = @($snaps | Sort-Object LastWriteTime, Name)
    $extra = $ordered.Count - 50
    for ($i = 0; $i -lt $extra; $i++) {
        Remove-Item -LiteralPath $ordered[$i].FullName -Force -ErrorAction SilentlyContinue
    }
}

function Write-WatchdogSnap([int]$ListenPid, [int]$RootPid, [string]$Why) {
    # One snap per recycle pass. Wait-PortFree retries must not write another.
    if ($script:WatchdogSnapWritten) { return }
    $script:WatchdogSnapWritten = $true
    # Evidence before taskkill. The kill erases the stalled process.
    $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMdd'T'HHmmss'Z'")
    $path = Join-Path $logDir ("watchdog-snap-" + $stamp + ".txt")
    if (Test-Path $path) {
        $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMdd'T'HHmmssfff'Z'")
        $path = Join-Path $logDir ("watchdog-snap-" + $stamp + ".txt")
    }
    $lines = New-Object System.Collections.Generic.List[string]
    [void]$lines.Add("when_utc=$stamp")
    [void]$lines.Add("why=$Why")
    [void]$lines.Add("listen_pid=$ListenPid")
    [void]$lines.Add("root_pid=$RootPid")
    [void]$lines.Add("parent_chain:")
    $shown = @(Get-BridgeAncestorChain -ListenPid $ListenPid)
    if ($shown.Count -eq 1 -and $null -ne $shown[0] -and $shown[0] -is [System.Array]) {
        $shown = @($shown[0])
    }
    foreach ($row in $shown) {
        if ($null -eq $row -or $row -is [System.Array]) { continue }
        [void]$lines.Add("  pid=$($row.pid) name=$($row.name) cmdline=$($row.cmdline)")
    }
    $cpu = "unavailable"
    $threads = "unavailable"
    try {
        $proc = Get-Process -Id $ListenPid -ErrorAction Stop
        $threads = [string]$proc.Threads.Count
        $cpu = [string]$proc.CPU
    } catch {
        $threads = "unavailable"
        $cpu = "unavailable"
    }
    [void]$lines.Add("thread_count=$threads")
    [void]$lines.Add("cpu_s=$cpu")
    [void]$lines.Add("tcp_${Port}:")
    try {
        $conns = @(Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue)
        if ($conns.Count -eq 0) {
            [void]$lines.Add("  none")
        } else {
            foreach ($c in $conns) {
                [void]$lines.Add("  state=$($c.State) pid=$($c.OwningProcess) remote=$($c.RemoteAddress):$($c.RemotePort)")
            }
        }
    } catch {
        [void]$lines.Add("  error=$($_.Exception.Message)")
    }
    $newest = ""
    try {
        $lag = Get-ChildItem -Path $logDir -Filter "loop-lag-*.log" -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending |
            Select-Object -First 1
        if ($lag) { $newest = [string]$lag.Name }
    } catch {
        $newest = ""
    }
    [void]$lines.Add("newest_loop_lag=$newest")
    [void]$lines.Add("serve_combined_tail:")
    $serve = Join-Path $logDir "serve-combined.log"
    if (Test-Path $serve) {
        try {
            $tail = @(Get-Content -Path $serve -Tail 40 -ErrorAction SilentlyContinue)
            foreach ($line in $tail) { [void]$lines.Add([string]$line) }
        } catch {
            [void]$lines.Add("error=$($_.Exception.Message)")
        }
    } else {
        [void]$lines.Add("missing")
    }
    $utf8 = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText($path, (($lines -join "`r`n") + "`r`n"), $utf8)
    Write-WatchLog "watchdog snap $path"
    Remove-OldWatchdogSnaps
}

function ConvertTo-KillReason([string]$Why) {
    if ($Why -match "requested") { return "requested" }
    if ($Why -match "port still held") { return "port-held" }
    return "crash-recycle"
}

function Write-KillIntent([int]$ListenPid, [int]$RootPid, [string]$Why) {
    # Before every taskkill, including a Wait-PortFree retry. Overwrites one file.
    $reason = ConvertTo-KillReason $Why
    $py = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    $path = Join-Path $logDir "kill-intent.json"
    if (Test-Path $py) {
        try {
            $null = & $py -m agent_bridge.restartctl kill-intent --logs-dir $logDir --pid $ListenPid --root-pid $RootPid --reason $reason
            if ($LASTEXITCODE -eq 0) {
                Write-WatchLog "kill-intent pid=$ListenPid root=$RootPid reason=$reason"
                return
            }
        } catch {
            Write-WatchLog "kill-intent helper failed: $($_.Exception.Message)"
        }
    }
    $utc = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    $body = '{"pid":' + $ListenPid + ',"root_pid":' + $RootPid + ',"reason":"' + $reason + '","utc":"' + $utc + '"}'
    $utf8 = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText($path, $body, $utf8)
    Write-WatchLog "kill-intent file pid=$ListenPid root=$RootPid reason=$reason"
}

function Invoke-TaskkillTree([int]$RootPid, [string]$Why, [int]$ListenPid = 0) {
    if ($RootPid -le 4) {
        Write-WatchLog "refusing taskkill of PID $RootPid ($Why)"
        return $false
    }
    if ($ListenPid -le 0) { $ListenPid = $RootPid }
    try {
        Write-WatchdogSnap -ListenPid $ListenPid -RootPid $RootPid -Why $Why
    } catch {
        Write-WatchLog "watchdog snap failed: $($_.Exception.Message)"
    }
    try {
        Write-KillIntent -ListenPid $ListenPid -RootPid $RootPid -Why $Why
    } catch {
        Write-WatchLog "kill-intent failed: $($_.Exception.Message)"
    }
    Write-WatchLog "taskkill /T /F PID $RootPid ($Why)"
    $killed = & taskkill.exe /PID $RootPid /T /F 2>&1
    $code = $LASTEXITCODE
    $text = (($killed | Out-String).Trim())
    if ($text) {
        Write-WatchLog "taskkill PID $RootPid exit=$code $text"
    } else {
        Write-WatchLog "taskkill PID $RootPid exit=$code"
    }
    return ($code -eq 0)
}

function Stop-OneListenerTree([int]$ListenPid, [string]$Why) {
    $root = Get-BridgeTreeRootPid -ListenPid $ListenPid
    if ($root -ne $ListenPid) {
        Write-WatchLog "Port $Port PID $ListenPid is under bridge tree root $root"
    }
    [void](Invoke-TaskkillTree -RootPid $root -Why $Why -ListenPid $ListenPid)
}

function Stop-PortListeners([string]$Why) {
    $seen = @{}
    foreach ($listenPid in @(Get-ListenPids)) {
        if ($seen.ContainsKey([string]$listenPid)) { continue }
        $seen[[string]$listenPid] = $true
        Stop-OneListenerTree -ListenPid $listenPid -Why $Why
    }
}

function Wait-PortFree([int]$Seconds = 15) {
    # BL-144: after a stale-listener kill, Windows can keep 8765 bound for
    # several seconds. Start-AgentBridge skips if anything is still listening,
    # which is how the 2026-08-18 Workstation recycle sat down for ~11 minutes.
    # BL-187: retries are taskkill /T /F on the launcher tree, not a single
    # process stop of the listen PID (that left Workstation's both-mode tree up).
    $deadline = (Get-Date).AddSeconds($Seconds)
    do {
        $pids = @(Get-ListenPids)
        if ($pids.Count -eq 0) { return $true }
        foreach ($listenPid in $pids) {
            Write-WatchLog "Port $Port still held by PID $listenPid - retry tree kill"
            Stop-OneListenerTree -ListenPid $listenPid -Why "port still held"
        }
        Start-Sleep -Milliseconds 400
    } while ((Get-Date) -lt $deadline)
    $left = @(Get-ListenPids)
    if ($left.Count -gt 0) {
        Write-WatchLog "Port $Port still listening after ${Seconds}s wait (PIDs $($left -join ','))"
        return $false
    }
    return $true
}

function Read-RequestedRestartRaw {
    # BL-067: consume-once + age guard are enforced by restartctl (tested).
    # Exit 0 + JSON on stdout = a fresh request was consumed; anything else = none.
    # Stderr stays off stdout so the JSON can be handed back to defer unchanged.
    $py = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $py)) { return $null }
    try {
        Push-Location $ProjectRoot
        $out = & $py -m agent_bridge.restartctl consume --logs-dir $logDir --max-age 600
        $code = $LASTEXITCODE
        if ($code -ne 0) { return $null }
        return (($out | Out-String).Trim())
    } catch {
        Write-WatchLog "restart marker check failed: $($_.Exception.Message)"
        return $null
    } finally {
        Pop-Location
    }
}

function Test-RestartVerified($OldPids, $NewPids, [bool]$HealthOk) {
    # Fail closed: no python, a thrown error, or a non-zero verdict is not a restart.
    $py = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $py)) { return $false }
    $oldTxt = (@($OldPids) -join ",")
    $newTxt = (@($NewPids) -join ",")
    $flag = if ($HealthOk) { "1" } else { "0" }
    try {
        # Do not pipe the native command. A pipe can clear $LASTEXITCODE on 5.1.
        $null = & $py -m agent_bridge.restartctl verdict --old-pids $oldTxt --new-pids $newTxt --health-ok $flag
        return ($LASTEXITCODE -eq 0)
    } catch {
        Write-WatchLog "restart verdict failed: $($_.Exception.Message)"
        return $false
    }
}

function Invoke-DeferRestart([string]$RawPayload) {
    $py = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $py)) {
        Write-WatchLog "restart defer skipped - python missing; marker already consumed"
        return
    }
    $tmp = Join-Path $logDir ".restart-defer-payload.json"
    try {
        $utf8 = New-Object System.Text.UTF8Encoding $false
        [System.IO.File]::WriteAllText($tmp, $RawPayload, $utf8)
        $out = & $py -m agent_bridge.restartctl defer --logs-dir $logDir --payload-file $tmp 2>&1
        $code = $LASTEXITCODE
        Write-WatchLog "restart defer exit=$code $(($out | Out-String).Trim())"
    } catch {
        Write-WatchLog "restart defer failed: $($_.Exception.Message)"
    } finally {
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    }
}

# --- BL-067: requested restart (watchdog-mediated) ---------------------------
# The restarter is structurally never a child of the bridge, so the AB-D35
# decapitation trap cannot fire: the action already returned, the audit row
# already landed, and this tick performs the stop/start it always does.
$rawReq = Read-RequestedRestartRaw
if ($rawReq -and -not $NoRestart) {
    $reqRestart = $rawReq | ConvertFrom-Json
    $who = if ($reqRestart.requester) { $reqRestart.requester } else { "unknown" }
    $beforePids = @(Get-ListenPids)
    $oldTxt = ($beforePids -join ",")
    Write-WatchLog "RESTART REQUESTED by '$who' (at $($reqRestart.requested_at)) - recycling tree; this is NOT a crash (listen_pids=$oldTxt)"
    try {
        Stop-PortListeners "requested restart"
        if (-not (Wait-PortFree 15)) {
            Write-WatchLog "Requested restart: port $Port still busy after wait"
        }
        Invoke-StartScript
        Start-Sleep -Seconds 10
    } catch {
        Write-WatchLog "Requested restart failed: $($_.Exception.Message)"
    }
    $afterReq = Test-BridgeHealth
    $newTxt = (@($afterReq.listen_pids) -join ",")
    # One try this tick. Do not fall through into the crash recycler - that
    # would be a second immediate attempt, and a still-healthy old PID would
    # be logged as an ordinary recovery and would clear the alert.
    if (Test-RestartVerified -OldPids $beforePids -NewPids $afterReq.listen_pids -HealthOk ([bool]$afterReq.ok)) {
        Write-Status @{
            status        = "restarted-by-request"
            ok            = $true
            listening     = $afterReq.listening
            listen_pids   = $afterReq.listen_pids
            http_ok       = $afterReq.http_ok
            db_ok         = $afterReq.db_ok
            last_action   = "requested_restart"
            requester     = $who
            alert         = $false
        }
        Clear-AlertIfPresent
        Write-WatchLog "RESTARTED by request pids=$newTxt old=$oldTxt"
        exit 0
    }
    $reason = "RESTART FAILED: old_pids=$oldTxt new_pids=$newTxt health=$($afterReq.ok)"
    Write-WatchLog $reason
    Write-Alert -Reason $reason -Health $afterReq
    Write-Status @{
        status        = "restart-failed"
        ok            = [bool]$afterReq.ok
        listening     = $afterReq.listening
        listen_pids   = $afterReq.listen_pids
        http_ok       = $afterReq.http_ok
        db_ok         = $afterReq.db_ok
        last_action   = "requested_restart_failed"
        requester     = $who
        error         = $reason
        alert         = $true
        alert_path    = $alertPath
    }
    Invoke-DeferRestart -RawPayload $rawReq
    exit 1
}

function Test-DeadPortProbe($Health) {
    # A closed port or "connection refused" is not a stalled listener.
    if (-not $Health.listening) { return $true }
    $err = [string]$Health.error
    if ($err -match '(?i)refused|unable to connect') { return $true }
    return $false
}

function Get-BridgeHealthForRecycle {
    # One failed probe is not a kill. A stall is re-checked twice more,
    # about 10s apart, and recycled only when every probe fails.
    # A dead port (connection refused) recycles after one 5s re-check,
    # unless that re-check finds the port listening with /health still down.
    # That case falls through to the same 2 x ~10s stalled re-probe.
    function Get-DeadPortFallback($Recheck) {
        if ($Recheck.ok) { return "ok" }
        if ($Recheck.listening) { return "reprobe" }
        return "recycle"
    }
    $health = Test-BridgeHealth
    if ($health.ok) { return $health }
    if (Test-DeadPortProbe $health) {
        Write-WatchLog "health connection refused; 5s re-check before recycle"
        Start-Sleep -Seconds 5
        $recheck = Test-BridgeHealth
        $next = ""
        $py = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
        if (Test-Path $py) {
            $listenFlag = "0"
            if ($recheck.listening) { $listenFlag = "1" }
            $okFlag = "0"
            if ($recheck.ok) { $okFlag = "1" }
            try {
                $out = & $py -m agent_bridge.restartctl dead-port-next --listening $listenFlag --health-ok $okFlag
                if ($LASTEXITCODE -eq 0) {
                    $parsed = (($out | Out-String).Trim())
                    if ($parsed -eq "ok" -or $parsed -eq "recycle" -or $parsed -eq "reprobe") {
                        $next = $parsed
                    }
                }
            } catch {
                Write-WatchLog "dead-port-next failed: $($_.Exception.Message)"
            }
        }
        if (-not $next) { $next = Get-DeadPortFallback $recheck }
        if ($next -eq "reprobe") {
            Write-WatchLog "port listening after dead-port re-check; stalled re-probe"
            $health = $recheck
        } else {
            return $recheck
        }
    }
    Write-WatchLog "health probe failed; re-probe up to 2 more times"
    $last = $health
    foreach ($try in 1, 2) {
        Start-Sleep -Seconds 10
        $last = Test-BridgeHealth
        if ($last.ok) {
            Write-WatchLog "health re-probe $try ok"
            return $last
        }
        Write-WatchLog "health re-probe $try failed: $($last.error)"
    }
    return $last
}

# --- main ---
$health = Get-BridgeHealthForRecycle

if ($health.ok) {
    Write-Status @{
        status        = "healthy"
        ok            = $true
        listening     = $health.listening
        listen_pids   = $health.listen_pids
        http_ok       = $health.http_ok
        db_ok         = $health.db_ok
        last_action   = "none"
        alert         = $false
    }
    Clear-AlertIfPresent
    Write-WatchLog "OK healthy pids=$($health.listen_pids -join ',')"
    exit 0
}

# Unhealthy
$reason = if ($health.error) { $health.error } else { "health probe failed (ok=false)" }
Write-WatchLog "UNHEALTHY: $reason"

$restarted = $false
$restartError = $null
if (-not $NoRestart) {
    try {
        # Kill stale listeners (timeout or refuse - both recycle; BL-144)
        Stop-PortListeners "stale listener"
        if (-not (Wait-PortFree 15)) {
            Write-WatchLog "Stale recycle: port $Port still busy - start may skip"
        }
        Write-WatchLog "Invoking Start-AgentBridge.ps1"
        Invoke-StartScript
        $restarted = $true
        # Start script spawns serve and returns; wait for bind
        Start-Sleep -Seconds 10
    } catch {
        $restartError = $_.Exception.Message
        Write-WatchLog "Restart failed: $restartError"
    }
}

$after = Test-BridgeHealth
$recovered = [bool]$after.ok

if ($recovered) {
    Write-Status @{
        status          = "recovered"
        ok              = $true
        listening       = $after.listening
        listen_pids     = $after.listen_pids
        http_ok         = $after.http_ok
        db_ok           = $after.db_ok
        last_action     = "restart"
        restarted       = $restarted
        prior_error     = $reason
        alert           = $false
    }
    Clear-AlertIfPresent
    Write-WatchLog "RECOVERED after restart pids=$($after.listen_pids -join ',')"
    exit 0
}

# Still down - raise alert for agents
$fullReason = $reason
if ($restartError) { $fullReason += " | restart_error: $restartError" }
if ($restarted -and -not $recovered) { $fullReason += " | restart attempted but still unhealthy" }

Write-Alert -Reason $fullReason -Health $after
Write-Status @{
    status        = "down"
    ok            = $false
    listening     = $after.listening
    listen_pids   = $after.listen_pids
    http_ok       = $after.http_ok
    db_ok         = $after.db_ok
    last_action   = $(if ($restarted) { "restart_failed" } else { "no_restart" })
    restarted     = $restarted
    error         = $fullReason
    alert         = $true
    alert_path    = $alertPath
}
Write-WatchLog "ALERT written - still down"
exit 1

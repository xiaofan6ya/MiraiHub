param(
    [int]$Port = 8790,
    [int]$DrainTimeout = 180,
    [int]$ReadyTimeout = 180
)

# Reliable restart: stop -> wait until the old owner is really gone -> start ->
# wait until ready. The old "stop, sleep 3s, start" sequence raced the drain:
# the second start hit "operation in progress", stop signals piled up, and every
# request in between got 503.
#
# ASCII only on purpose: Windows PowerShell decodes BOM-less UTF-8 as ANSI, and a
# CJK path in this file would be mangled into a non-existent directory.

$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root
$daemon = Join-Path $PSScriptRoot 'daemon.ps1'
$log = Join-Path $root 'logs\restart-run.log'

function Write-Log([string]$text) {
    $line = "[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $text
    # Tee-Object has no -Encoding on Windows PowerShell 5.1; write explicitly.
    Add-Content -LiteralPath $log -Value $line -Encoding UTF8
    Write-Host $line
}

function Invoke-Daemon {
    param([string[]]$DaemonArgs)
    & powershell -NoProfile -ExecutionPolicy Bypass -File $daemon @DaemonArgs -Port $Port *> $null
    return $LASTEXITCODE
}

Write-Log "restart: port=$Port drain_timeout=$DrainTimeout ready_timeout=$ReadyTimeout"

# Record the worker that is serving right now, so "did it really restart" is
# answerable by evidence instead of trust:
#   before: worker pid + start time
#   after : worker pid + start time (must differ and be newer)
function Get-WorkerInfo {
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if (-not $conn) { return $null }
    $proc = Get-Process -Id $conn.OwningProcess -ErrorAction SilentlyContinue
    if (-not $proc) { return $null }
    return [pscustomobject]@{ Pid = $proc.Id; Started = $proc.StartTime }
}

$before = Get-WorkerInfo
if ($before) {
    Write-Log ("before: worker pid={0} started={1:yyyy-MM-dd HH:mm:ss}" -f $before.Pid, $before.Started)
} else {
    Write-Log "before: nothing listening on $Port"
}

$stopCode = Invoke-Daemon -DaemonArgs @('-Stop', '-WaitTimeout', "$DrainTimeout")
Write-Log "stop returned $stopCode (0=stopped 4=draining 5=nothing running 6=status unknown)"

# Wait for the old owner to disappear. Status exit code: 0 ready, 4
# draining/starting, 5 no owner, 6 unknown.
#
# Important: the supervisor may bring the service back on its own before we get
# to start anything (that is what happened at 15:23 on 2026-12-09: stop returned
# 0, a new owner was ready 26s later). Treat "already ready" as success instead
# of waiting forever for "no owner" and then reporting a false failure.
$deadline = (Get-Date).AddSeconds($DrainTimeout)
$gone = $false
$alreadyReady = $false
while ((Get-Date) -lt $deadline) {
    $statusCode = Invoke-Daemon -DaemonArgs @('-Status')
    if ($statusCode -eq 5) { $gone = $true; break }
    if ($statusCode -eq 0) { $gone = $true; $alreadyReady = $true; break }
    Start-Sleep -Seconds 3
}
if (-not $gone) {
    Write-Log "still draining after ${DrainTimeout}s - NOT starting a second instance"
    exit 4
}
if ($alreadyReady) {
    Write-Log "supervisor already brought a new owner up - skipping start"
    exit 0
}
Write-Log "old owner is gone, starting"

$startCode = Invoke-Daemon -DaemonArgs @('-Detach', '-StartTimeoutSec', "$ReadyTimeout")
Write-Log "start returned $startCode"

$readyDeadline = (Get-Date).AddSeconds($ReadyTimeout)
$ready = $false
while ((Get-Date) -lt $readyDeadline) {
    if ((Invoke-Daemon -DaemonArgs @('-Status')) -eq 0) { $ready = $true; break }
    Start-Sleep -Seconds 3
}

if ($ready) {
    $after = Get-WorkerInfo
    if ($after) {
        Write-Log ("after: worker pid={0} started={1:yyyy-MM-dd HH:mm:ss}" -f $after.Pid, $after.Started)
    }
    $changed = $false
    if ($after -and $before) {
        $changed = ($after.Pid -ne $before.Pid) -or ($after.Started -gt $before.Started)
    } elseif ($after -and -not $before) {
        $changed = $true
    }
    if (-not $changed) {
        # A "ready" answer from the same process means the stop never took effect.
        Write-Log "WARNING: same worker as before - the old process did NOT restart"
        exit 4
    }
    Write-Log "restart done: ready on port $Port (worker replaced)"
    exit 0
}
Write-Log "restart finished but service is not ready yet - check logs\admin.log"
exit 4

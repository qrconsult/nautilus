<#
.SYNOPSIS
    Watchdog for stuck Antigravity sessions in Orca.

.DESCRIPTION
    Periodically checks `orca agent list --json` for Antigravity agents whose
    state is `working` but whose `updatedAt` is older than the threshold.
    A stuck turn does NOT react to delivered mail (verified), so this script
    only ALERTS: it writes a markdown alert, appends to a log and marks the
    active Orca worktree unread. It never re-dispatches workers or sends mail.

    Alerts are de-duplicated with a cooldown per session ID.
#>
param(
    [int]$StaleMinutes = 5,
    [int]$CooldownMinutes = 30,
    [string]$Root = 'D:\qrconsult_backup\nautilus'
)

$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$cli = $env:ORCA_CLI_COMMAND
if (-not $cli) { $cli = (Get-Command orca.exe -ErrorAction SilentlyContinue).Source }
if (-not $cli) { $cli = 'C:\Users\user\AppData\Local\Programs\orca\resources\bin\orca.exe' }
if (-not (Test-Path $cli)) { exit 0 }

$reports = Join-Path $Root 'reports'
if (-not (Test-Path $reports)) { New-Item -ItemType Directory -Force -Path $reports | Out-Null }
$statePath = Join-Path $reports 'antigravity-watchdog-state.json'
$alertPath = Join-Path $reports 'antigravity-watchdog-alert.md'
$logPath   = Join-Path $reports 'antigravity-watchdog.log'

# Last-alert timestamp per session (avoid alert spam).
$state = @{}
if (Test-Path $statePath) {
    try {
        $loaded = (Get-Content $statePath -Raw -Encoding UTF8) | ConvertFrom-Json
        foreach ($p in $loaded.PSObject.Properties) { $state[$p.Name] = [int64]$p.Value }
    } catch { $state = @{} }
}

$raw = & $cli agent list --json 2>$null
if (-not $raw) { exit 0 }
try { $obj = ($raw -join "`n") | ConvertFrom-Json } catch { exit 0 }

$agents = @($obj.result.agents | Where-Object {
    $_.agent -eq 'antigravity' -and $_.state -eq 'working'
})

$now = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
$alerts = @()

foreach ($a in $agents) {
    $updated = [int64]$a.updatedAt
    $idleMin = ($now - $updated) / 60000
    if ($idleMin -lt $StaleMinutes) { continue }

    $sid = [string]$a.orcaSessionId
    $last = 0
    if ($state.ContainsKey($sid)) { $last = [int64]$state[$sid] }
    if (($now - $last) -lt ($CooldownMinutes * 60000)) { continue }

    $state[$sid] = $now
    $title = [string]$a.title
    $alerts += "- **$sid** — $title — простой $([math]::Round($idleMin, 1)) мин (порог $StaleMinutes мин)"
}

$state | ConvertTo-Json -Depth 4 | Set-Content $statePath -Encoding UTF8

if ($alerts.Count -eq 0) { exit 0 }

$ts = (Get-Date).ToString('s')
$body = @"
# Antigravity watchdog — $ts

Обнаружены зависшие сессии (state = `working`, без активности более $StaleMinutes мин):

$($alerts -join "`n")

Восстановление: открыть вкладку чата в Orca и отправить «продолжай».
Почта через `orca orchestration send` мёртвый turn НЕ оживляет — повторно воркеров не запускать.
Детали: `orca agent show <id> --json`, `orca orchestration inbox --run <run_id> --json`.
"@
$body | Set-Content $alertPath -Encoding UTF8
Add-Content $logPath -Value "$ts alerted $($alerts.Count) session(s)" -Encoding UTF8

# Visible signal in the Orca sidebar.
& $cli worktree set --worktree active --unread --json 2>$null | Out-Null
exit 0

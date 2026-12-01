<#
.SYNOPSIS
    Starts the Nautilus local development stack as two isolated OS processes.

.DESCRIPTION
    Performs pre-flight Django system and migration checks, verifies the target
    TCP port is free, launches `manage.py run_scheduler` as a background worker
    process logging to `logs\scheduler_dev.{out,err}.log`, and runs Django's
    `manage.py runserver` in the foreground. Stopping `runserver` (e.g. Ctrl+C)
    terminates the scheduler child process in a `finally` block.

.PARAMETER BindHost
    Interface address for Django runserver. Defaults to 127.0.0.1.

.PARAMETER Port
    TCP port for Django runserver. Defaults to 8000.
#>
[CmdletBinding()]
param(
    [string]$BindHost = '127.0.0.1',
    [ValidateRange(1, 65535)]
    [int]$Port = 8000
)

$ErrorActionPreference = 'Stop'

# Логи планировщика и веб-сервера читаются как UTF-8. Без этого Python берёт
# кодировку локали (cp1251) и кириллица в файлах превращается в мусор.
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $RepoRoot '.venv\Scripts\python.exe'

if (-not (Test-Path -LiteralPath $Python)) {
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if ($gitCmd) {
        $commonLines = & $gitCmd.Source -C $RepoRoot rev-parse --git-common-dir 2>$null
        if ($LASTEXITCODE -eq 0 -and $commonLines) {
            $commonDir = ($commonLines | Select-Object -First 1).Trim()
            if (-not [string]::IsNullOrWhiteSpace($commonDir)) {
                if (-not [System.IO.Path]::IsPathRooted($commonDir)) {
                    $commonDir = Join-Path $RepoRoot $commonDir
                }
                $commonParent = Split-Path -Parent ([System.IO.Path]::GetFullPath($commonDir))
                $fallbackPython = Join-Path $commonParent '.venv\Scripts\python.exe'
                if (Test-Path -LiteralPath $fallbackPython) {
                    $Python = $fallbackPython
                }
            }
        }
    }
}

if (-not (Test-Path -LiteralPath $Python)) {
    [Console]::Error.WriteLine("[start_dev] ERROR: Virtual environment Python not found at '$Python'. Run 'uv sync' in '$RepoRoot' first.")
    exit 1
}

Push-Location $RepoRoot
try {
    Write-Host '[start_dev] Running Django system check...' -ForegroundColor Cyan
    & $Python manage.py check
    if ($LASTEXITCODE -ne 0) {
        [Console]::Error.WriteLine("[start_dev] ERROR: 'manage.py check' failed with exit code $LASTEXITCODE.")
        exit $LASTEXITCODE
    }

    Write-Host '[start_dev] Checking database migrations...' -ForegroundColor Cyan
    & $Python manage.py migrate --check
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[start_dev] Unapplied migrations detected. Running 'manage.py migrate'..." -ForegroundColor Yellow
        & $Python manage.py migrate
        if ($LASTEXITCODE -ne 0) {
            [Console]::Error.WriteLine("[start_dev] ERROR: 'manage.py migrate' failed with exit code $LASTEXITCODE.")
            exit $LASTEXITCODE
        }
    }

    $existingListeners = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if ($existingListeners) {
        $pids = ($existingListeners | Select-Object -ExpandProperty OwningProcess -Unique) -join ', '
        [Console]::Error.WriteLine("[start_dev] ERROR: Port $Port is already in use (PID(s): $pids). Stop the existing listener or pass -Port <port>.")
        exit 1
    }

    $LogsDir = Join-Path $RepoRoot 'logs'
    if (-not (Test-Path -LiteralPath $LogsDir)) {
        New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null
    }

    $OutLog = Join-Path $LogsDir 'scheduler_dev.out.log'
    $ErrLog = Join-Path $LogsDir 'scheduler_dev.err.log'

    function Stop-ProcessTree {
        param([int]$RootPid)
        $children = Get-CimInstance Win32_Process -Filter "ParentProcessId = $RootPid" -ErrorAction SilentlyContinue
        foreach ($child in $children) {
            Stop-ProcessTree -RootPid ([int]$child.ProcessId)
        }
        Stop-Process -Id $RootPid -Force -ErrorAction SilentlyContinue
    }

    Write-Host "[start_dev] Starting scheduler worker (logs: $OutLog, $ErrLog)..." -ForegroundColor Cyan
    $schedProc = $null
    try {
        $schedProc = Start-Process -FilePath $Python `
            -ArgumentList 'manage.py', 'run_scheduler' `
            -WorkingDirectory $RepoRoot `
            -RedirectStandardOutput $OutLog `
            -RedirectStandardError $ErrLog `
            -NoNewWindow `
            -PassThru

        Write-Host "[start_dev] Scheduler worker started (PID $($schedProc.Id))." -ForegroundColor Green
        Write-Host "[start_dev] Starting web server at http://${BindHost}:${Port}/ (press Ctrl+C to stop both)..." -ForegroundColor Cyan

        # Django runserver writes HTTP request logs to stderr; prevent PS from treating them as errors.
        $prevErrorAction = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $Python manage.py runserver "${BindHost}:${Port}"
        }
        finally {
            $ErrorActionPreference = $prevErrorAction
        }
    }
    finally {
        if ($schedProc) {
            $schedProc.Refresh()
            if (-not $schedProc.HasExited) {
                Write-Host "[start_dev] Stopping scheduler worker (PID $($schedProc.Id))..." -ForegroundColor Yellow
                Stop-ProcessTree -RootPid $schedProc.Id
            }
        }
    }
}
finally {
    Pop-Location
}

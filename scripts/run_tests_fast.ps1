#Requires -Version 5.1
<#
    Fast local test loop for Nautilus.

    Excludes tests tagged @network (real HTTP/CLI calls with 60-90s timeouts).
    The full suite remains available with:
        .\.venv\Scripts\python.exe manage.py test
#>

$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $RepoRoot '.venv\Scripts\python.exe'

if (-not (Test-Path $Python)) {
    throw "Python not found: $Python"
}

Push-Location $RepoRoot
try {
    & $Python manage.py test `
        --exclude-tag=network `
        apps.accounts `
        apps.strategies `
        apps.execution `
        apps.market_data `
        apps.decision `
        apps.core `
        $args
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}

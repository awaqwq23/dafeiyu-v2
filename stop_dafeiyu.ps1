param([string]$Python = 'python')
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (-not $env:DAFEIYU_DATA_DIR) { $env:DAFEIYU_DATA_DIR = Join-Path $PSScriptRoot 'data' }
& (Join-Path $PSScriptRoot 'tools\host_agent.ps1') -Action stop
& $Python supervisor.py --stop
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

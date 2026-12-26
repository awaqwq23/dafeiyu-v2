param([switch]$Managed, [switch]$ExplicitStop)
$ErrorActionPreference = 'Stop'
if (-not $Managed) {
    & (Join-Path $PSScriptRoot '一键启动大肥鱼v2.exe') --stop
    exit $LASTEXITCODE
}
Set-Location -LiteralPath $PSScriptRoot
$env:DOCKER_CONTEXT = 'desktop-linux'
$env:COMPOSE_PROJECT_NAME = 'dafeiyu-v2'
$env:COMPOSE_FILE = Join-Path $PSScriptRoot 'docker-compose.yml'
$env:DAFEIYU_RESTART_POLICY = 'on-failure'
& (Join-Path $PSScriptRoot 'tools\dependency_updater.ps1') -Action stop
& (Join-Path $PSScriptRoot 'tools\host_agent.ps1') -Action stop
# An engine already stopped is a successful, idempotent shutdown.
$ErrorActionPreference = 'Continue'
docker info --format '{{.ServerVersion}}' 2>$null | Out-Null
$engineReady = $LASTEXITCODE -eq 0
$ErrorActionPreference = 'Stop'
if ($engineReady) {
    $owned = @(docker ps --filter 'label=com.docker.compose.project=dafeiyu-v2' --format '{{.ID}}')
    if ($LASTEXITCODE -ne 0) { throw 'Unable to inspect Dafeiyu containers.' }
    # An explicit stop without an owner must not shut down an unrelated idle engine.
    if ($ExplicitStop -and $owned.Count -eq 0) { exit 0 }
    # Preserve the QQ container and its device identity across ordinary window closes.
    docker compose stop
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $others = @(docker ps -q)
    if ($LASTEXITCODE -ne 0) { throw 'Unable to inspect remaining containers.' }
    if ($others.Count -gt 0) { exit 0 }
    docker desktop stop --timeout 120
    if ($LASTEXITCODE -ne 0) { throw 'Docker Desktop failed to stop.' }
}
# Verify only Docker's WSL distribution; leave every other distribution alone.
$running = @(wsl.exe --list --running --quiet) | ForEach-Object { ($_ -replace "`0", '').Trim() }
if ($LASTEXITCODE -ne 0) { throw 'Unable to inspect running WSL distributions.' }
if ($running -contains 'docker-desktop') {
    if (-not $engineReady) {
        throw 'Docker engine is unavailable but its WSL is running. Could not verify whether other workloads are active.'
    }
    wsl.exe --terminate docker-desktop
    if ($LASTEXITCODE -ne 0) { throw 'Unable to stop the docker-desktop WSL distribution.' }
    $running = @(wsl.exe --list --running --quiet) | ForEach-Object { ($_ -replace "`0", '').Trim() }
    if ($LASTEXITCODE -ne 0 -or $running -contains 'docker-desktop') { throw 'docker-desktop is still running.' }
}
exit 0

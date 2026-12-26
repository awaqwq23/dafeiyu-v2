param([switch]$Build, [switch]$Managed, [switch]$NoBrowser, [switch]$Recover)
if (-not $Managed) {
    $launcher = Join-Path $PSScriptRoot '一键启动大肥鱼v2.exe'
    $launcherArgs = @()
    if ($Build) { $launcherArgs += '--build' }
    if ($NoBrowser) { $launcherArgs += '--no-browser' }
    & $launcher @launcherArgs
    exit $LASTEXITCODE
}

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$env:DOCKER_CONTEXT = 'desktop-linux'
$env:COMPOSE_PROJECT_NAME = 'dafeiyu-v2'
$env:COMPOSE_FILE = Join-Path $PSScriptRoot 'docker-compose.yml'
$env:DAFEIYU_RESTART_POLICY = 'on-failure'

Write-Host '[1/4] Checking Docker Engine...'
$ErrorActionPreference = 'Continue'
docker info --format 'Docker {{.ServerVersion}} ready' 2>$null | Out-Null
$engineReady = $LASTEXITCODE -eq 0
$ErrorActionPreference = 'Stop'
if (-not $engineReady) {
    $desktop = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
    if ((Test-Path -LiteralPath $desktop) -and -not (Get-Process -Name 'com.docker.backend' -ErrorAction SilentlyContinue)) {
        # An interrupted Windows restart can leave the CLI reporting "already running" with no backend.
        Start-Process -FilePath $desktop -WindowStyle Hidden
    } else {
        docker desktop start --timeout 120
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(120)
    do {
        $ErrorActionPreference = 'Continue'
        docker info --format '{{.OSType}}' 2>$null | Out-Null
        $engineReady = $LASTEXITCODE -eq 0
        $ErrorActionPreference = 'Stop'
        if ($engineReady) { break }
        Start-Sleep -Seconds 2
    } while ([DateTime]::UtcNow -lt $deadline)
    if (-not $engineReady) { throw 'The local desktop-linux engine is unavailable.' }
}

if ($Recover) {
    # QQ may be reconnecting while its containers are already up. Preserve the login session.
    $running = @(docker compose ps --status running --services)
    if ($LASTEXITCODE -eq 0 -and $running -contains 'dafeiyu-core' -and $running -contains 'astrbot' -and $running -contains 'neronet') {
        exit 0
    }
}

docker compose config --quiet
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

& (Join-Path $PSScriptRoot 'tools\dependency_updater.ps1') -Action stop
Write-Host '[2/4] Stopping the host-mode supervisor if it is running...'
$nativePid = Join-Path $PSScriptRoot 'data\supervisor.pid'
if (Test-Path -LiteralPath $nativePid) {
    $previousDataDir = $env:DAFEIYU_DATA_DIR
    try {
        $env:DAFEIYU_DATA_DIR = Join-Path $PSScriptRoot 'data'
        & (Join-Path $PSScriptRoot 'stop_dafeiyu.ps1')
    } finally {
        $env:DAFEIYU_DATA_DIR = $previousDataDir
    }
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

Write-Host '[3/4] Preparing AstrBot & NeroNet config under ./data ...'
python docker/astrbot/init_astrbot.py --compose
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host '[4/4] Starting dafeiyu-core + astrbot + neronet...'
$upArgs = @('compose', 'up', '-d', '--wait', '--wait-timeout', '120')
$dependencyOverride = Join-Path $PSScriptRoot '.dependency-updater\compose.json'
if (Test-Path -LiteralPath $dependencyOverride) {
    $upArgs = @('compose', '-f', 'docker-compose.yml', '-f', $dependencyOverride, 'up', '-d', '--wait', '--wait-timeout', '120')
}
if ($Build) {
    docker compose build dafeiyu-core
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    if (-not (Test-Path -LiteralPath $dependencyOverride)) {
        docker compose build neronet
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
}
docker @upArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

& (Join-Path $PSScriptRoot 'tools\dependency_updater.ps1') -Action start
try {
    & (Join-Path $PSScriptRoot 'tools\host_agent.ps1') -Action start
} catch {
    Write-Warning "Host Agent failed to start: $_"
}

Write-Host ''
Write-Host '=== Dafeiyu v2 Docker Stack Ready ==='
Write-Host '  Dafeiyu Console : http://127.0.0.1:18765'
Write-Host '  Host Agent API  : http://127.0.0.1:18790/health'
Write-Host '  QQ Browser Login: http://127.0.0.1:16080/vnc.html?autoconnect=1&resize=scale'
Write-Host '  NeroNet Status  : http://127.0.0.1:15100/status'
Write-Host '  AstrBot Admin   : http://127.0.0.1:16185'

exit 0

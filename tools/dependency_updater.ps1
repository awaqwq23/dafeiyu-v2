param([ValidateSet('start', 'stop', 'status')][string]$Action = 'status')
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$state = Join-Path $root '.dependency-updater'
$script = Join-Path $PSScriptRoot 'dependency_updater.py'
New-Item -ItemType Directory -Path $state -Force | Out-Null
$pidFile = Join-Path $state 'pid'
$control = New-Object System.Threading.Mutex($false, 'Local\DafeiyuDependencyUpdaterControl')
$locked = $false
try {
    try { $locked = $control.WaitOne(2200000) } catch [System.Threading.AbandonedMutexException] { $locked = $true }
    if (-not $locked) { throw 'Timed out waiting for updater control.' }
$worker = $null
if (Test-Path -LiteralPath $pidFile) {
    $workerId = 0
    if ([int]::TryParse((Get-Content -LiteralPath $pidFile -Raw).Trim(), [ref]$workerId)) {
        $candidate = Get-CimInstance Win32_Process -Filter "ProcessId=$workerId" -ErrorAction SilentlyContinue
        if ($candidate -and $candidate.CommandLine -and $candidate.CommandLine.Contains($script)) { $worker = $candidate }
    }
}
if (-not $worker) {
    # Also find a worker between process creation and its PID-file handshake.
    $worker = Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains($script) } | Select-Object -First 1
}
if ($Action -eq 'status') {
    Write-Output "Updater running: $([bool]$worker)"
    $statusFile = Join-Path $state 'status.json'
    if (Test-Path -LiteralPath $statusFile) { Get-Content -LiteralPath $statusFile }
} elseif ($Action -eq 'stop') {
    if ($worker) {
        # A newly launched worker clears old stop requests before publishing its PID.
        $deadline = (Get-Date).AddSeconds(30)
        do {
            $published = Test-Path -LiteralPath $pidFile
            if ($published) { $published = (Get-Content -LiteralPath $pidFile -Raw).Trim() -eq [string]$worker.ProcessId }
            if ($published -or -not (Get-Process -Id $worker.ProcessId -ErrorAction SilentlyContinue)) { break }
            Start-Sleep -Milliseconds 100
        } while ((Get-Date) -lt $deadline)
        if (-not $published -and (Get-Process -Id $worker.ProcessId -ErrorAction SilentlyContinue)) {
            throw 'Updater did not complete its startup handshake; refusing to stop Docker during an unknown transaction.'
        }
        Set-Content -LiteralPath (Join-Path $state 'stop') -Value 'stop'
        # Finish any update/rollback transaction before stopping the Docker stack.
        if (Get-Process -Id $worker.ProcessId -ErrorAction SilentlyContinue) {
            Wait-Process -Id $worker.ProcessId -Timeout 2100 -ErrorAction Stop
        }
    }
} elseif (-not $worker) {
    $python = (Get-Command python.exe -ErrorAction Stop).Source
    $launched = Start-Process -FilePath $python -ArgumentList @('"' + $script + '"') -WorkingDirectory $root -WindowStyle Hidden -PassThru
    $deadline = (Get-Date).AddSeconds(30)
    do {
        if ((Test-Path -LiteralPath $pidFile) -and (Get-Content -LiteralPath $pidFile -Raw).Trim() -eq [string]$launched.Id) { break }
        if ($launched.HasExited) { throw 'Updater exited before publishing its startup handshake.' }
        Start-Sleep -Milliseconds 100
    } while ((Get-Date) -lt $deadline)
    if (-not (Test-Path -LiteralPath $pidFile) -or (Get-Content -LiteralPath $pidFile -Raw).Trim() -ne [string]$launched.Id) {
        throw 'Updater startup handshake timed out.'
    }
}

} finally {
    if ($locked) { $control.ReleaseMutex() }
    $control.Dispose()
}

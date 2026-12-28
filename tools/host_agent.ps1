param(
    [ValidateSet('start', 'stop', 'status', 'restart')][string]$Action = 'status',
    [int]$Port = 18790,
    [string]$Bind = '0.0.0.0'
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$dataDir = if ($env:DAFEIYU_DATA_DIR) { $env:DAFEIYU_DATA_DIR } else { Join-Path $root 'data' }
$stateDir = Join-Path $dataDir 'host_agent'
$pidFile = Join-Path $stateDir 'pid'
$stdoutLog = Join-Path $stateDir 'stdout.log'
$stderrLog = Join-Path $stateDir 'stderr.log'
$script = Join-Path $PSScriptRoot 'host_agent.py'
New-Item -ItemType Directory -Path $stateDir -Force | Out-Null

function Get-HostAgentWorker {
    if (Test-Path -LiteralPath $pidFile) {
        $workerId = 0
        if ([int]::TryParse((Get-Content -LiteralPath $pidFile -Raw -ErrorAction SilentlyContinue).Trim(), [ref]$workerId)) {
            $candidate = Get-CimInstance Win32_Process -Filter "ProcessId=$workerId" -ErrorAction SilentlyContinue
            if ($candidate -and $candidate.CommandLine -and $candidate.CommandLine.IndexOf($script, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
                return $candidate
            }
        }
    }
    return Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($script, [StringComparison]::OrdinalIgnoreCase) -ge 0 } |
        Select-Object -First 1
}

function Test-HostAgentHealth {
    try {
        $req = [System.Net.HttpWebRequest]::Create("http://127.0.0.1:$Port/health")
        $req.Method = 'GET'
        $req.Timeout = 1500
        $req.Proxy = $null
        $resp = $req.GetResponse()
        $code = [int]$resp.StatusCode
        $resp.Close()
        return ($code -eq 200)
    } catch {
        return $false
    }
}

function Stop-HostAgent {
    $worker = Get-HostAgentWorker
    if ($worker) {
        Stop-Process -Id $worker.ProcessId -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 300
    }
    if (Test-Path -LiteralPath $pidFile) {
        Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
    }
}

function Start-HostAgent {
    $worker = Get-HostAgentWorker
    if ($worker -and (Test-HostAgentHealth)) {
        Write-Host "Host Agent already running (PID $($worker.ProcessId), port $Port)."
        return
    }
    if ($worker) {
        Stop-HostAgent
    }
    $python = (Get-Command python.exe -ErrorAction Stop).Source
    $argsList = @(
        "`"$script`"",
        '--host', $Bind,
        '--port', "$Port",
        '--data-dir', "`"$dataDir`"",
        '--pid-file', "`"$pidFile`""
    )
    $launched = Start-Process -FilePath $python -ArgumentList $argsList `
        -WorkingDirectory $root -WindowStyle Hidden `
        -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog -PassThru
    $deadline = (Get-Date).AddSeconds(20)
    do {
        if ((Test-HostAgentHealth) -and (Get-NetTCPConnection -LocalPort $Port -State Listen -OwningProcess $launched.Id -ErrorAction SilentlyContinue)) {
            Write-Host "Host Agent ready (PID $($launched.Id), http://127.0.0.1:$Port)."
            return
        }
        if ($launched.HasExited) {
            $err = if (Test-Path -LiteralPath $stderrLog) { Get-Content -LiteralPath $stderrLog -Raw } else { '' }
            throw "Host Agent exited early (code $($launched.ExitCode)): $err"
        }
        Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $deadline)
    throw "Host Agent health check timed out on port $Port. See $stderrLog"
}

switch ($Action) {
    'status' {
        $worker = Get-HostAgentWorker
        $healthy = Test-HostAgentHealth
        Write-Output "Host Agent running: $([bool]$worker) (healthy: $healthy, port: $Port)"
        if ($worker) { Write-Output "PID: $($worker.ProcessId)" }
    }
    'stop' {
        Stop-HostAgent
        Write-Host 'Host Agent stopped.'
    }
    'start' {
        Start-HostAgent
    }
    'restart' {
        Stop-HostAgent
        Start-HostAgent
    }
}

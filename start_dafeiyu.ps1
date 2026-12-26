param(
    [string]$Python = 'python',
    [int]$WaitSeconds = 60
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if ($WaitSeconds -lt 1) { throw 'WaitSeconds must be positive.' }
if (-not $env:DAFEIYU_DATA_DIR) { $env:DAFEIYU_DATA_DIR = Join-Path $PSScriptRoot 'data' }
if (-not (Test-Path -LiteralPath 'core/app.py')) { throw 'Missing core/app.py; implement the Core HTTP entry point before starting.' }
$pythonCommand = (Get-Command $Python -ErrorAction Stop).Source
$dataPath = [IO.Path]::GetFullPath($env:DAFEIYU_DATA_DIR)
New-Item -ItemType Directory -Path $dataPath -Force | Out-Null
Start-Process -FilePath $pythonCommand -ArgumentList @('supervisor.py') `
    -WorkingDirectory $PSScriptRoot -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $dataPath 'supervisor.stdout.log') `
    -RedirectStandardError (Join-Path $dataPath 'supervisor.stderr.log') | Out-Null
try {
    & (Join-Path $PSScriptRoot 'tools\host_agent.ps1') -Action start
} catch {
    Write-Warning "Host Agent failed to start: $_"
}
$deadline = (Get-Date).AddSeconds($WaitSeconds)
do {
    try {
        $req = [System.Net.HttpWebRequest]::Create('http://127.0.0.1:8765/health')
        $req.Method = 'GET'
        $req.Timeout = 1500
        $req.Proxy = $null
        $resp = $req.GetResponse()
        $code = [int]$resp.StatusCode
        $resp.Close()
        if ($code -eq 200) {
            Write-Host 'Console: http://127.0.0.1:8765'
            exit 0
        }
    } catch { }
    Start-Sleep -Milliseconds 400
} while ((Get-Date) -lt $deadline)
throw "Core health check timed out. Check $dataPath\supervisor.stderr.log and supervisor_state.json."

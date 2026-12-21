param(
    [string]$BindHost = "0.0.0.0",
    [int]$Port = 8300,
    [string]$JoinToken = "",
    [switch]$NoConfirm
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

$VenvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    Write-Host "Creating virtual environment (.venv)..." -ForegroundColor Cyan
    python -m venv (Join-Path $RepoRoot ".venv")
    & $VenvPy -m pip install -r (Join-Path $RepoRoot "requirements.txt")
}

$ArgsList = @("run.py", "--host", $BindHost, "--port", "$Port", "--allow-network")
if ($JoinToken) {
    $ArgsList += @("--join-token", $JoinToken)
}
if ($NoConfirm) {
    $ArgsList += "--no-confirm"
}

Write-Host "Starting multi-machine hub on http://${BindHost}:${Port} ..." -ForegroundColor Green
& $VenvPy @ArgsList

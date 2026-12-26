param(
    [Parameter(Mandatory=$true)][ValidateSet("claude","codex","antigravity","gemini","qwen","kimi","kilo","copilot","codebuddy")][string]$Agent,
    [Parameter(Mandatory=$true)][string]$Hub,
    [string]$JoinToken = "",   # needed once for a new machine; the hub remembers its Tailscale address
    [string]$Machine = $env:COMPUTERNAME,
    [string]$Hardware = "",
    [string]$Tags = "",
    [string]$Role = "",
    [string]$Label = ""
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

$ArgsList = @("wrapper.py", $Agent, "--hub", $Hub, "--machine", $Machine)
if ($JoinToken){ $ArgsList += @("--join-token", $JoinToken) }
if ($Hardware) { $ArgsList += @("--hardware", $Hardware) }
if ($Tags)     { $ArgsList += @("--tags", $Tags) }
if ($Role)     { $ArgsList += @("--role", $Role) }
if ($Label)    { $ArgsList += @("--label", $Label) }

Write-Host "Joining $Agent ($Machine) to hub $Hub ..." -ForegroundColor Green
& $VenvPy @ArgsList

param(
    [string]$EnvFile = "",
    [string]$FrappeUrl = "",
    [string]$FrappeSite = "",
    [string]$PaperclipUrl = "",
    [switch]$Provision,
    [switch]$Once,
    [switch]$DryRun,
    [switch]$NoHttp
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$AgentOsRoot = Join-Path $RepoRoot "ism-agent-os"
$DefaultEnv = Join-Path $AgentOsRoot "paperclip\.env.paperclip"

if (-not $EnvFile -and (Test-Path $DefaultEnv)) {
    $EnvFile = $DefaultEnv
}

if ($FrappeUrl) { $env:FRAPPE_URL = $FrappeUrl }
if ($FrappeSite) { $env:FRAPPE_SITE = $FrappeSite }
if ($PaperclipUrl) { $env:PAPERCLIP_URL = $PaperclipUrl }

Push-Location $AgentOsRoot
try {
    if ($Provision) {
        $provArgs = @("-m", "paperclip.scripts.provision_paperclip")
        if ($EnvFile) { $provArgs += @("--env-file", $EnvFile) }
        if (-not $DryRun) { $provArgs += "--apply" }
        Write-Host "Provisioning ISM Flat Actor Mesh into Paperclip..." -ForegroundColor Cyan
        & python @provArgs
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }

    $bridgeArgs = @("-m", "paperclip.bridge.frappe_to_paperclip")
    if ($EnvFile) { $bridgeArgs += @("--env-file", $EnvFile) }
    if ($Once) { $bridgeArgs += "--once" }
    if ($DryRun) { $bridgeArgs += "--dry-run" }
    if ($NoHttp) { $bridgeArgs += "--no-http" }

    Write-Host "Starting localhost Frappe <-> Paperclip bridge..." -ForegroundColor Green
    & python @bridgeArgs
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}

# Aegis DSH Gateway — AI-Friendly Non-Interactive One-Click CLI Installer (Windows PowerShell)
# Usage:
#   irm https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.ps1 | iex
# Options (via env vars for `irm | iex`):
#   $env:AEGIS_USE_CN = "1"
#   $env:AEGIS_PORT = "8778"
#   $env:AEGIS_INSTALL_DIR = "$HOME\.aegis-gateway"
$ErrorActionPreference = "Stop"

$RepoUrl = if ($env:AEGIS_REPO_URL) { $env:AEGIS_REPO_URL } else { "https://github.com/yanyu03/DSH_GetAway.git" }
$InstallDir = if ($env:AEGIS_INSTALL_DIR) { $env:AEGIS_INSTALL_DIR } else { Join-Path $HOME ".aegis-gateway" }
$Port = if ($env:AEGIS_PORT) { [int]$env:AEGIS_PORT } else { 8778 }
$UseCn = ($env:AEGIS_USE_CN -eq "1" -or $env:AEGIS_USE_CN -eq "true")

Write-Host "=== Aegis DSH Gateway One-Click CLI Installer (Windows) ==="

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw "[ERROR] git is required. Please install Git for Windows first."
}

if (Test-Path (Join-Path $InstallDir ".git")) {
    Write-Host "[1/4] Updating existing repo at $InstallDir ..."
    git -C $InstallDir pull --ff-only origin main
} else {
    Write-Host "[1/4] Cloning $RepoUrl -> $InstallDir ..."
    git clone --depth 1 $RepoUrl $InstallDir
}

Write-Host "[2/4] Installing Python venv & running self-test ..."
$InstallScript = Join-Path $InstallDir "easy-to-play\install.ps1"
if ($UseCn) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File $InstallScript -CnMirror -CheckOnly
} else {
    & powershell -NoProfile -ExecutionPolicy Bypass -File $InstallScript -CheckOnly
}

$DshHome = if ($env:DSH_HOME) { $env:DSH_HOME } else { Join-Path $HOME ".dsh" }
$PatchFile = Join-Path $DshHome "profiles\desktop\cordis.patch.yml"
$DshClaimed = $false
if (Test-Path $PatchFile) {
    Write-Host "[3/4] Detected DSH desktop profile -> running idempotent auto-claim & lifecycle hook ..."
    $VenvPy = Join-Path $InstallDir ".venv-easy\Scripts\python.exe"
    & $VenvPy (Join-Path $InstallDir "easy-to-play\claim_dsh.py") --port $Port
    $DshClaimed = $true
} else {
    Write-Host "[3/4] DSH desktop profile not found; skipped DSH auto-claim."
}

Write-Host "[4/4] Done."
$Summary = @{
    ok = $true
    install_dir = $InstallDir
    port = $Port
    dsh_claimed = $DshClaimed
    dashboard_url = "http://127.0.0.1:$Port/ui"
    health_url = "http://127.0.0.1:$Port/health"
    claim_mcp_cmd = "$InstallDir\.venv-easy\Scripts\python.exe $InstallDir\easy-to-play\claim_mcp.py"
} | ConvertTo-Json -Compress
Write-Output $Summary

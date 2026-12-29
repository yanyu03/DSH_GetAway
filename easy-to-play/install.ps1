# Aegis Gateway EasyToPlay One-Click Installer (Windows PowerShell 5.1 / 7)
# Usage:
#   powershell -ExecutionPolicy Bypass -File easy-to-play\install.ps1
#   powershell -ExecutionPolicy Bypass -File easy-to-play\install.ps1 -CnMirror
#   powershell -ExecutionPolicy Bypass -File easy-to-play\install.ps1 -CheckOnly
param(
    [switch]$CnMirror,
    [switch]$CheckOnly
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

$PyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $PyCmd) { $PyCmd = Get-Command py -ErrorAction SilentlyContinue }
if (-not $PyCmd) {
    Write-Error "[ERROR] Python 3.10+ not found. Please install Python 3 first."
    exit 1
}

Write-Host "[1/5] Using Python: $(& $PyCmd.Source --version)"
$VenvDir = Join-Path $RepoRoot ".venv-easy"
if (-not (Test-Path $VenvDir)) {
    Write-Host "[2/5] Creating virtual environment at $VenvDir ..."
    & $PyCmd.Source -m venv $VenvDir
} else {
    Write-Host "[2/5] Reusing existing virtual environment at $VenvDir"
}

$PipBin = Join-Path $VenvDir "Scripts\pip.exe"
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
$ReqFile = Join-Path $RepoRoot "requirements-easy.txt"

if ($CnMirror) {
    Write-Host "[3/5] Installing EasyToPlay dependencies via Tsinghua PyPI mirror ..."
    & $PipBin install -q -i https://pypi.tuna.tsinghua.edu.cn/simple -r $ReqFile
} else {
    Write-Host "[3/5] Installing EasyToPlay dependencies ..."
    & $PipBin install -q -r $ReqFile
}

$EnvFile = Join-Path $RepoRoot ".env"
$EnvExample = Join-Path $RepoRoot ".env.example"
if ((-not (Test-Path $EnvFile)) -and (Test-Path $EnvExample)) {
    Copy-Item $EnvExample $EnvFile
    Write-Host "[4/5] Created .env from .env.example"
} else {
    Write-Host "[4/5] .env ready"
}

Write-Host "[5/5] Running serialized command-frame & PostLifeSpan self-test ..."
$env:PYTHONPATH = $RepoRoot
& $VenvPy -m pytest -q (Join-Path $RepoRoot "tests\test_aegis_fastapi.py")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($CheckOnly) {
    Write-Host "[OK] EasyToPlay self-test passed (-CheckOnly mode)."
    exit 0
}

$HostAddr = if ($env:AEGIS_HOST) { $env:AEGIS_HOST } else { "127.0.0.1" }
$Port = if ($env:AEGIS_PORT) { $env:AEGIS_PORT } else { "8799" }
Write-Host ""
Write-Host "=== Aegis EasyToPlay Gateway v1.0.0-beta Ready ==="
Write-Host "  Health      : http://$HostAddr`:$Port/health"
Write-Host "  RuntimeFeel : http://$HostAddr`:$Port/gw/feel"
Write-Host "  Cmd Status  : http://$HostAddr`:$Port/gw/cmd/status"
Write-Host "  Demo Script : $VenvPy easy-to-play\demo_cmd_frame.py"
Write-Host ""
& $VenvPy -m uvicorn aegis_fastapi.app:app --host $HostAddr --port $Port

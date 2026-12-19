param(
    [string]$CsvDir = "",
    [switch]$Reseed,
    [int]$Port = 5050
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

if ($CsvDir) {
    $env:CSV_DIR = (Resolve-Path $CsvDir).Path
    Write-Host "[stage] Using CSV_DIR=$($env:CSV_DIR)" -ForegroundColor Cyan
}
$env:USE_TF = "0"
$env:PORT = "$Port"

# 1. Start persistent laya-serve GPU daemon if port 8000 isn't already listening
$layaUp = $false
try {
    $r = Invoke-WebRequest -Uri "http://127.0.0.1:8000/health" -TimeoutSec 2 -UseBasicParsing -Proxy $null
    if ($r.StatusCode -eq 200) { $layaUp = $true }
} catch {}

if (-not $layaUp) {
    Write-Host "[stage] Starting laya-serve (multilingual, CUDA) on 127.0.0.1:8000..." -ForegroundColor Yellow
    $layaCmd = 'Set-Location "' + $RepoRoot + '"; $env:LAYA_HOST="127.0.0.1"; $env:LAYA_PORT="8000"; $env:LAYA_DEVICE="cuda"; $env:LAYA_PRELOAD="1"; $env:LAYA_MODELS="multilingual"; $env:LAYA_MAX_LOADED="1"; uv run --no-sync laya-serve'
    Start-Process powershell -ArgumentList "-NoExit", "-Command", $layaCmd | Out-Null
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Seconds 1
        try {
            $r = Invoke-WebRequest -Uri "http://127.0.0.1:8000/health" -TimeoutSec 2 -UseBasicParsing -Proxy $null
            if ($r.StatusCode -eq 200) { $layaUp = $true; break }
        } catch {}
    }
    if (-not $layaUp) { Write-Host "[stage] Warning: laya-serve not ready yet; continuing (Flask will attach or fall back)." -ForegroundColor DarkYellow }
}

# 2. Stop any stale listener on $Port BEFORE reseeding so Windows releases demo_zero.db lock
Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique |
    ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 500

# 3. Optional clean reseed for unseen final-round CSV packs
if ($Reseed) {
    if (Test-Path "$RepoRoot\demo_zero.db") {
        Remove-Item "$RepoRoot\demo_zero.db" -Force
    }
    Write-Host "[stage] Reseeding demo_zero.db from CSV_DIR..." -ForegroundColor Cyan
    & "$RepoRoot\.venv\Scripts\python.exe" -m demo_zero.cli --reseed --check
}

Write-Host "[stage] Starting AXIOM ZERO Web Server at http://127.0.0.1:$Port" -ForegroundColor Green
Write-Host "[stage] Citizen Portal: http://127.0.0.1:$Port/ | Officer Console: http://127.0.0.1:$Port/console" -ForegroundColor Green
& "$RepoRoot\.venv\Scripts\python.exe" -m demo_zero.web

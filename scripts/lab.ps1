# lab.ps1 - unified operations for the 21 Agents Trading Lab (Windows)
# (Developer 3, spec P0-1 / P1-3)
#
#   .\scripts\lab.ps1 setup        install backend + frontend dependencies
#   .\scripts\lab.ps1 start        preflight + start backend & frontend
#   .\scripts\lab.ps1 stop         graceful stop (engine writes a checkpoint)
#   .\scripts\lab.ps1 health       health-check both services
#   .\scripts\lab.ps1 backup       timestamped backup of state files
#   .\scripts\lab.ps1 restore <dir>  restore state from a backup
param([Parameter(Position=0)][string]$Command = "",
      [Parameter(Position=1)][string]$Arg1 = "")

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path "$PSScriptRoot\..").Path
Set-Location $Root
$Run = "$Root\.run"; $Logs = "$Root\logs"; $Backups = "$Root\backups"
$BackendUrl = "http://127.0.0.1:8000"; $FrontendUrl = "http://127.0.0.1:3000"
New-Item -ItemType Directory -Force -Path $Run, $Logs, $Backups | Out-Null

function Fail($m) { Write-Host "ERROR: $m" -ForegroundColor Red; exit 1 }
function Note($m) { Write-Host "[lab] $m" }

function Test-PortFree([int]$Port, $name) {
  try {
    $l = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
    $l.Start(); $l.Stop()
  } catch { Fail "port $Port is already in use - stop the running instance ($name)" }
}

function Preflight {
  Note "preflight: python / deps / node / ports / config / storage"
  if (-not (Get-Command python -ErrorAction SilentlyContinue)) { Fail "python not found - install Python 3.10+ first" }
  if (-not (Get-Command node -ErrorAction SilentlyContinue)) { Fail "node not found - install Node 18+ first" }
  python -c "import fastapi, uvicorn, pandas, numpy" 2>$null
  if ($LASTEXITCODE -ne 0) { Fail "backend dependencies missing - run: .\scripts\lab.ps1 setup" }
  if (-not (Test-Path "$Root\config\config.json")) { Fail "config\config.json missing" }
  python -c "import json; json.load(open('config/config.json'))" 2>$null
  if ($LASTEXITCODE -ne 0) { Fail "config\config.json is not valid for this build" }
  Test-PortFree 8000 "backend"
  Test-PortFree 3000 "frontend"
  New-Item -ItemType Directory -Force -Path "$Root\state" | Out-Null
  if (-not (Test-Path "$Root\frontend\package-lock.json")) { Fail "frontend lockfile missing - run setup" }
  Note "preflight OK"
}

function Stop-Lab {
  foreach ($svc in @("frontend", "backend")) {
    $pidFile = "$Run\$svc.pid"
    if (Test-Path $pidFile) {
      $p = [int](Get-Content $pidFile)
      try {
        Note "stopping $svc (pid $p) - graceful checkpoint"
        Stop-Process -Id $p -ErrorAction SilentlyContinue
        Wait-Process -Id $p -Timeout 15 -ErrorAction SilentlyContinue
      } catch {}
      Remove-Item $pidFile -ErrorAction SilentlyContinue
    } else { Note "$svc not running (no pid file)" }
  }
  Note "stopped"
}

switch ($Command) {
  "setup" {
    Note "installing pinned backend dependencies"
    python -m pip install -r "$Root\requirements-lock.txt"
    if ($LASTEXITCODE -ne 0) { Fail "pip install failed" }
    Note "installing frontend dependencies from the lockfile (npm ci)"
    Push-Location "$Root\frontend"
    npm ci --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { Fail "npm ci failed - check Node 18+" }
    npm run build
    if ($LASTEXITCODE -ne 0) { Fail "frontend build failed" }
    Pop-Location
    Note "setup complete"
  }
  "start" {
    Preflight
    Note "starting backend (API on 127.0.0.1:8000)"
    Push-Location "$Root\backend"
    $b = Start-Process -FilePath "python" -ArgumentList "run.py" `
      -RedirectStandardOutput "$Logs\backend-console.log" `
      -RedirectStandardError "$Logs\backend-console.err.log" -PassThru -NoNewWindow
    Pop-Location
    $b.Id | Out-File "$Run\backend.pid"
    $ok = $false
    foreach ($i in 1..60) {
      try { Invoke-WebRequest "$BackendUrl/api/health" -UseBasicParsing -TimeoutSec 2 | Out-Null; $ok = $true; break }
      catch { Start-Sleep 1 }
    }
    if (-not $ok) { Fail "backend did not become healthy in 60s - see logs\backend-console.log" }
    Note "backend healthy"
    Note "starting frontend (dashboard on 127.0.0.1:3000)"
    Push-Location "$Root\frontend"
    $f = Start-Process -FilePath "cmd" -ArgumentList "/c npm run start" `
      -RedirectStandardOutput "$Logs\frontend-console.log" `
      -RedirectStandardError "$Logs\frontend-console.err.log" -PassThru -NoNewWindow
    Pop-Location
    $f.Id | Out-File "$Run\frontend.pid"
    Note "lab running: dashboard $FrontendUrl - API $BackendUrl (docs at /docs)"
  }
  "stop" { Stop-Lab }
  "health" {
    $ok = 0
    try {
      $h = Invoke-RestMethod "$BackendUrl/api/health" -TimeoutSec 3
      Note ("backend: {0}; reasons: {1}" -f $h.status, ($h.reason_codes -join ","))
    } catch { Note "backend: DOWN - start with .\scripts\lab.ps1 start"; $ok = 1 }
    try { Invoke-WebRequest $FrontendUrl -UseBasicParsing -TimeoutSec 3 | Out-Null; Note "frontend: UP" }
    catch { Note "frontend: DOWN"; $ok = 1 }
    exit $ok
  }
  "backup" {
    $ts = Get-Date -Format "yyyyMMdd-HHmmss"
    $dest = "$Backups\state-$ts"
    New-Item -ItemType Directory -Force -Path $dest | Out-Null
    if (Test-Path "$Root\backend\state") {
      New-Item -ItemType Directory -Force -Path "$dest\engine-state" | Out-Null
      Copy-Item "$Root\backend\state\*" "$dest\engine-state\" -Recurse -Force
    }
    if (Test-Path "$Root\state") { Copy-Item "$Root\state" $dest -Recurse -Force }
    Note "backup written to $dest (retention: newest 10 kept)"
    Get-ChildItem $Backups -Directory -Filter "state-*" | Sort-Object Name -Descending |
      Select-Object -Skip 10 | Remove-Item -Recurse -Force
  }
  "restore" {
    if (-not $Arg1) { Fail "usage: .\scripts\lab.ps1 restore backups\state-<timestamp>" }
    if (-not (Test-Path $Arg1)) { Fail "backup directory not found: $Arg1" }
    Stop-Lab
    if (Test-Path "$Arg1\engine-state") {
      New-Item -ItemType Directory -Force -Path "$Root\backend\state" | Out-Null
      Copy-Item "$Arg1\engine-state\*" "$Root\backend\state\" -Recurse -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path "$Arg1\state") {
      New-Item -ItemType Directory -Force -Path "$Root\state" | Out-Null
      Copy-Item "$Arg1\state\*" "$Root\state\" -Recurse -Force -ErrorAction SilentlyContinue
    }
    Note "state restored from $Arg1 - restart with .\scripts\lab.ps1 start"
  }
  default { Write-Host "usage: .\scripts\lab.ps1 {setup|start|stop|health|backup|restore <dir>}"; exit 64 }
}

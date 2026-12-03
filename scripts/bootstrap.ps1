<#
.SYNOPSIS
  Set up and start Alfred on a Windows laptop (PROFILE=dev).

.DESCRIPTION
  Idempotent; safe to re-run. It:
    1. checks for Docker Desktop (running), Python 3.11+ and Git;
    2. creates .venv and installs the host tooling (tools/requirements.txt);
    3. creates .env from .env.example if missing, generating STATUS_PAGE_TOKEN,
       and reports (by NAME only, never value) any settings still to fill in;
    4. creates config/owner.yaml from the example if missing;
    5. runs tools/gen_compose.py and `docker compose up -d --build`;
    6. waits for the orchestrator health check.
  It never prints secret values.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\bootstrap.ps1
#>
[CmdletBinding()]
param([switch]$NoStart)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Write-Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Fail($msg) { Write-Host "ERROR: $msg" -ForegroundColor Red; exit 1 }

# ---- 1. Prerequisites -------------------------------------------------------
Write-Step 'Checking prerequisites'
foreach ($cmd in 'docker', 'git', 'python') {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) { Fail "$cmd not found on PATH" }
}
$pyVer = & python -c "import sys; print('%d.%d' % sys.version_info[:2])"
if ([version]$pyVer -lt [version]'3.11') { Fail "Python 3.11+ required (found $pyVer)" }
& docker info --format '{{.ServerVersion}}' *> $null
if ($LASTEXITCODE -ne 0) { Fail 'Docker Desktop is not running. Start it (WSL2 backend) and re-run.' }

# ---- 2. Host tooling venv ---------------------------------------------------
Write-Step 'Preparing .venv'
if (-not (Test-Path .venv)) { & python -m venv .venv }
$Py = Join-Path $Root '.venv\Scripts\python.exe'
& $Py -m pip install --quiet --disable-pip-version-check -r tools\requirements.txt
if ($LASTEXITCODE -ne 0) { Fail 'pip install failed' }

# ---- 3. .env ----------------------------------------------------------------
if (-not (Test-Path .env)) {
    Write-Step 'Creating .env from .env.example'
    $token = & $Py -c "import secrets; print(secrets.token_urlsafe(32))"
    (Get-Content .env.example -Raw) -replace 'STATUS_PAGE_TOKEN=.*', "STATUS_PAGE_TOKEN=$token" |
        Set-Content .env -NoNewline -Encoding utf8
}
$envMap = @{}
foreach ($line in Get-Content .env) {
    if ($line -match '^\s*([A-Z0-9_]+)\s*=\s*(.*)$') { $envMap[$Matches[1]] = $Matches[2] }
}
$missing = @()
foreach ($key in 'DISCORD_BOT_TOKEN', 'OWNER_DISCORD_ID', 'DISCORD_APPLICATION_ID', 'STATUS_PAGE_TOKEN') {
    $v = $envMap[$key]
    if (-not $v -or $v -match '^(replace-with|0+$)') { $missing += $key }
}
if ($missing.Count) {
    Write-Host "Fill these in .env (see README 'Owner setup checklist'): $($missing -join ', ')" -ForegroundColor Yellow
}

# ---- 4. Owner profile -------------------------------------------------------
if (-not (Test-Path config\owner.yaml)) {
    Write-Step 'Creating config/owner.yaml from the example (edit your location!)'
    Copy-Item config\owner.example.yaml config\owner.yaml
}

# ---- 5. Generate + start ----------------------------------------------------
Write-Step 'Generating docker-compose.yml from agent manifests'
& $Py tools\gen_compose.py
if ($LASTEXITCODE -ne 0) { Fail 'gen_compose.py failed' }

if ($NoStart) { Write-Step 'Skipping start (-NoStart)'; exit 0 }
if ($missing -contains 'STATUS_PAGE_TOKEN') { Fail 'STATUS_PAGE_TOKEN must be set before starting' }

Write-Step 'Building and starting containers'
& docker compose up -d --build
if ($LASTEXITCODE -ne 0) { Fail 'docker compose up failed' }

# ---- 6. Health --------------------------------------------------------------
$port = if ($envMap['ORCHESTRATOR_PORT']) { $envMap['ORCHESTRATOR_PORT'] } else { '8100' }
Write-Step "Waiting for Alfred on http://127.0.0.1:$port/health"
for ($i = 0; $i -lt 30; $i++) {
    try {
        $h = Invoke-RestMethod -Uri "http://127.0.0.1:$port/health" -TimeoutSec 2
        if ($h.status -eq 'ok') { Write-Host "Alfred is up (profile: $($h.profile))." -ForegroundColor Green; exit 0 }
    } catch { Start-Sleep -Seconds 2 }
}
Fail 'Alfred did not become healthy; run: docker compose logs orchestrator'

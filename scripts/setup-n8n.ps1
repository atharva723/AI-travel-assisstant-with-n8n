<#
.SYNOPSIS
  (Re)import and activate the 6 modular n8n travel flows into the Docker gateway.

.DESCRIPTION
  Does a clean, deterministic setup so there are never duplicate workflows:
    1. tears down the n8n container + volume,
    2. imports the flow JSONs from n8n/flows/ (mounted at /flows),
    3. publishes (activates) each imported workflow,
    4. starts the gateway so the webhooks go live on http://localhost:5679/webhook/<flow>.

  Requires Docker Desktop running and n8n/.env.n8n present (copy from the .example).
  Run this once after cloning, or again whenever you edit a flow in n8n/flows/.

.EXAMPLE
  scripts/setup-n8n.ps1
#>
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Test-Docker {
    try { docker info *> $null; return $true } catch { return $false }
}

if (-not (Test-Docker)) {
    throw "Docker is not running. Start Docker Desktop and try again."
}

if (-not (Test-Path "n8n/.env.n8n")) {
    throw "n8n/.env.n8n not found. Copy n8n/.env.n8n.example to n8n/.env.n8n and fill in your API keys."
}

Write-Host "[setup-n8n] Tearing down any existing gateway + volume (clean import)..." -ForegroundColor Cyan
docker compose down -v *> $null

Write-Host "[setup-n8n] Importing the 6 flows from n8n/flows/ ..." -ForegroundColor Cyan
docker compose run --rm --no-deps n8n import:workflow --separate --input=/flows | Out-Null

Write-Host "[setup-n8n] Publishing (activating) each flow..." -ForegroundColor Cyan
$publish = @'
n8n list:workflow | grep -E "^[A-Za-z0-9]+\|" | cut -d"|" -f1 | while read id; do
  [ -n "$id" ] && n8n publish:workflow --id="$id";
done
'@
docker compose run --rm --no-deps --entrypoint /bin/sh n8n -c $publish | Out-Null

Write-Host "[setup-n8n] Starting the gateway..." -ForegroundColor Cyan
docker compose up -d n8n | Out-Null

# Wait for n8n to answer its health endpoint.
$ready = $false
for ($i = 0; $i -lt 40; $i++) {
    try {
        if ((Invoke-WebRequest "http://localhost:5679/healthz" -TimeoutSec 3 -UseBasicParsing).StatusCode -eq 200) {
            $ready = $true; break
        }
    } catch {}
    Start-Sleep -Seconds 2
}
if (-not $ready) { throw "n8n did not become healthy on http://localhost:5679" }

Write-Host "[setup-n8n] Done. 6 flows live at http://localhost:5679/webhook/<flow>" -ForegroundColor Green

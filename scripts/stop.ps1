<#
.SYNOPSIS
  Stop the n8n gateway container (keeps the volume + imported flows).

.DESCRIPTION
  The FastAPI backend runs in the foreground (stop it with Ctrl+C). This script
  stops the Docker n8n gateway. The named volume is preserved, so the imported
  flows survive - next scripts/start.ps1 brings them straight back up.

  To also wipe the flows/volume, run: docker compose down -v

.EXAMPLE
  scripts/stop.ps1
#>
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

try { docker info *> $null } catch {
    Write-Host "[stop] Docker is not running - nothing to stop." -ForegroundColor Yellow
    return
}

Write-Host "[stop] Stopping the n8n gateway..." -ForegroundColor Cyan
docker compose stop n8n | Out-Null
Write-Host "[stop] Done. Flows are preserved in the volume." -ForegroundColor Green

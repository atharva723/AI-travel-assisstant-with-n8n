<#
.SYNOPSIS
  One-command startup for the AI Travel Planner (Ollama + n8n gateway + FastAPI).

.DESCRIPTION
  Brings the whole stack up in the right order:
    1. Ollama   - starts `ollama serve` if it isn't already running; warns if a
                  required model is missing.
    2. n8n      - `docker compose up -d n8n` (best-effort). If Docker is down, the
                  app still runs; hotels/flights just fall back to limited data.
                  On the first run (flows not imported yet) it auto-runs setup-n8n.ps1.
    3. Backend  - starts uvicorn in the foreground; open http://localhost:8000.

  Press Ctrl+C to stop the backend. Use scripts/stop.ps1 to stop the n8n gateway.

.PARAMETER Port
  Backend port (default 8000).

.EXAMPLE
  scripts/start.ps1
#>
[CmdletBinding()]
param(
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    throw "Virtualenv not found at .venv. Create it and install deps first (python -m venv .venv; .\.venv\Scripts\python.exe -m pip install -r requirements.txt)"
}

function Test-Http($url) {
    try { return (Invoke-WebRequest $url -TimeoutSec 3 -UseBasicParsing).StatusCode -eq 200 } catch { return $false }
}
function Test-Docker {
    try { docker info *> $null; return $true } catch { return $false }
}

# 1. Ollama -------------------------------------------------------------------
Write-Host "[start] Checking Ollama..." -ForegroundColor Cyan
if (-not (Test-Http "http://localhost:11434/api/tags")) {
    $ollama = Get-Command ollama -ErrorAction SilentlyContinue
    if (-not $ollama) {
        throw "Ollama is not installed or not on PATH. Install from https://ollama.com then: ollama pull llama3.2; ollama pull nomic-embed-text"
    }
    Write-Host "[start] Starting Ollama..." -ForegroundColor Cyan
    Start-Process -FilePath $ollama.Source -ArgumentList "serve" -WindowStyle Hidden
    for ($i = 0; $i -lt 15; $i++) { if (Test-Http "http://localhost:11434/api/tags") { break }; Start-Sleep 2 }
}
if (Test-Http "http://localhost:11434/api/tags") {
    $tags = (Invoke-WebRequest "http://localhost:11434/api/tags" -UseBasicParsing).Content
    foreach ($m in @("llama3.2", "nomic-embed-text")) {
        if ($tags -notmatch [regex]::Escape($m)) {
            Write-Warning "Ollama model '$m' not found. Run: ollama pull $m"
        }
    }
    Write-Host "[start] Ollama ready." -ForegroundColor Green
} else {
    Write-Warning "Ollama did not come up on :11434 - chat/itinerary LLM calls will fail."
}

# 2. n8n gateway (best-effort) ------------------------------------------------
Write-Host "[start] Checking n8n gateway..." -ForegroundColor Cyan
if (Test-Docker) {
    if (Test-Path "n8n/.env.n8n") {
        docker compose up -d n8n | Out-Null
        for ($i = 0; $i -lt 20; $i++) { if (Test-Http "http://localhost:5679/healthz") { break }; Start-Sleep 2 }

        # First-run detection: if a known webhook 404s, the flows aren't imported yet.
        $flowsLive = $false
        try {
            $null = Invoke-WebRequest "http://localhost:5679/webhook/get_food" -Method POST `
                    -Body '{"destination":"Tokyo","travel_dates":{"start":"2026-01-01","end":"2026-01-02"}}' `
                    -ContentType 'application/json' -TimeoutSec 15 -UseBasicParsing
            $flowsLive = $true
        } catch {
            if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -ne 404) { $flowsLive = $true }
        }
        if (-not $flowsLive) {
            Write-Host "[start] Flows not imported yet - running scripts/setup-n8n.ps1 (one-time, ~2 min)..." -ForegroundColor Yellow
            & (Join-Path $PSScriptRoot "setup-n8n.ps1")
        }
        Write-Host "[start] n8n gateway ready at http://localhost:5679" -ForegroundColor Green
    } else {
        Write-Warning "n8n/.env.n8n missing - skipping n8n. Copy n8n/.env.n8n.example and run scripts/setup-n8n.ps1 for live hotels/flights."
    }
} else {
    Write-Warning "Docker is not running - starting without the n8n gateway. Hotels/flights will be limited (in-process fallback)."
}

# 3. Backend (foreground) -----------------------------------------------------
Write-Host "[start] Starting FastAPI on http://localhost:$Port  (Ctrl+C to stop)" -ForegroundColor Green
& $py -m uvicorn backend.main:app --host 127.0.0.1 --port $Port

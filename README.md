# ✈️ AI Travel Planner

A **local-first** AI travel planner. The LLM (**Ollama · llama3.2**) and embeddings
(**nomic-embed-text**) run on your machine; a **FastAPI** backend serves a hand-built
HTML/CSS/JS frontend and orchestrates real-data travel tools.

Two experiences:

1. **Chat concierge** — streaming chat that pulls **live data** through the n8n flows
   (a deterministic destination + intent router), grounded on real attractions,
   restaurants, hotels, flights and weather, with the curated city-guide **RAG / FAISS**
   knowledge base as a clearly-marked fallback, plus your remembered preferences.
2. **Itinerary builder** — a small **multi-agent** pipeline that gathers **live data**
   (attractions, restaurants, hotels, flights, weather) in parallel and composes a
   day-by-day plan.

> **Live-first, graceful fallback:** both the *chat* and *itinerary* paths prefer live
> n8n data and fall back to in-process tools (or, for chat, the local RAG guides) when
> the gateway is down — surfacing which tools ran and a disclaimer when an answer is
> served from the offline fallback.

---

## 🏗️ Architecture

```
Browser (static HTML/CSS/JS)
        │            served by FastAPI at http://localhost:8000
        ▼
   FastAPI backend  ──►  Ollama (llama3.2 + nomic-embed-text)
        │
        ├── Chat:      n8n live flows (router) → RAG fallback + SQLite memory
        ├── Itinerary: LangGraph → n8n gateway (get_dynamic_travel_intel)
        │              with in-process tool fallback (below)
        └── Tools:     OpenTripMap · Geoapify · Apify · Aviationstack
                       · Open-Meteo · Frankfurter · Ticketmaster
```

**Itinerary pipeline — n8n modular flows, then plan + validate:**

```
gather → orchestrator → dynamic_intel → planner (LLM, day-by-day streaming) → validate
                              │  6 modular n8n flows, called concurrently:
                              │    get_places · get_food · get_stays · get_flights
                              │    · get_logistics · scrape_intel (Apify)
                              └  per-flow fallback → in-process tool (offline-capable)
```

- **n8n as a Tool Orchestration Gateway** — each data domain is its **own n8n workflow
  + webhook** under one base URL (`N8N_BASE_URL`). `dynamic_intel` calls the six
  concurrently. See [`docs/n8n_workflow.md`](docs/n8n_workflow.md) and the importable
  flows in [`n8n/flows/`](n8n/flows).
- **Per-flow fallback** — if any flow's webhook is disabled/unreachable, **that one
  domain** falls back to its in-process tool, so a missing n8n or a single broken flow
  never sinks the plan. With `N8N_ENABLED=false` (default) everything runs on the
  in-process tools — fully offline.
- **Deterministic routing in both surfaces** — the itinerary needs every domain each
  time (so it calls all six directly), while chat uses a **deterministic router**
  (`backend/rag/live_router.py`): it detects the destination (session memory or a
  geocoding-validated candidate — works for any city) and the intent (food / stays /
  flights / weather / attractions), calls the matching flows, and grounds the LLM on the
  result; RAG city guides are the marked fallback. n8n fills the *same* state keys the
  tools do, so the planner, validator and frontend are unchanged.
- **UI transparency** — while live tools run, the UI shows which ones are being
  consulted; when an answer comes from the offline fallback (gateway down), a disclaimer
  is shown. Chat surfaces this via `status`/`disclaimer` SSE frames; the itinerary via
  its live agent-log stream.
- **Flow results are cached** — every flow's non-empty result is cached in the in-memory
  TTL cache (keyed by flow + destination + dates + interests), shared by chat + itinerary,
  so repeated requests don't re-hit the providers. Flights use `flights_cache_ttl_s`
  (default 24h; Aviationstack's free tier is 100 req/month); other flows use
  `n8n_cache_ttl_s` (default 6h). Empty/failed responses aren't cached.
- **No fabricated data** — when live data is unavailable (gateway down *and* the
  in-process tool has no key/connectivity), tools return an **honest empty result** and
  the UI shows a "service unavailable" disclaimer, rather than inventing fake
  places/hotels/restaurants.
- **Loop-free** — validate runs once (checks budget/pace/dietary, computes the cost
  breakdown) and always approves.
- **Flights** derive the origin from the user's saved `home_city` (memory) and are
  woven into day 1's note + total cost. **Events** are injected as activities on
  their matching dates.

| Layer | Technology |
|---|---|
| LLM | Ollama · llama3.2 (local) |
| Embeddings | nomic-embed-text via Ollama |
| Vector store (chat RAG) | FAISS (plain top-k cosine) |
| Agents | LangGraph (n8n gateway + in-process fallback) |
| Backend | FastAPI + uvicorn |
| Frontend | Static HTML/CSS/JS (served by FastAPI) |
| Cache | In-memory TTL |
| Session DB | SQLite (aiosqlite) |

### Live-data tools
| Tool | API | Key | In itinerary pipeline |
|---|---|---|---|
| Attractions/places | OpenTripMap | `OPENTRIPMAP_API_KEY` | ✅ |
| Restaurants | Geoapify (OpenStreetMap) | `GEOAPIFY_API_KEY` | ✅ |
| Hotels/lodging | Apify Google Hotels | `APIFY_TOKEN` | ✅ |
| Flights | Aviationstack (live schedules; fares estimated) | `AVIATIONSTACK_KEY` | ✅ |
| Scrape/enrichment | Apify rag-web-browser | `APIFY_TOKEN` | ✅ |
| Events | Ticketmaster | `TICKETMASTER_API_KEY` | ✅ |
| Weather | Open-Meteo | — (free) | ✅ |
| Currency | Frankfurter | — (free) | endpoint only |

> No public Airbnb API exists — lodging uses Hotellook instead. Every key is a free
> tier; leaving a key blank simply degrades that one tool.

---

## ⚡ Quick Start

### 1 — Prerequisites
```bash
python --version            # 3.11+

# Ollama — https://ollama.com/download
ollama serve
ollama pull llama3.2
ollama pull nomic-embed-text
```

### 2 — Install
```bash
cd ai-travel-planner
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # macOS / Linux
pip install -r requirements.txt
```

### 3 — Configure keys (optional but recommended)
```bash
cp .env.example .env
# Fill in the free-tier keys you want (see .env.example for signup URLs).
# The app runs with zero keys — tools with a missing key return an honest empty
# result (no fabricated data) and the UI shows a "service unavailable" note.
```

### 4 — Build the chat RAG index (one-time; rerun when guides change)
```bash
python -m backend.rag.ingest
```

### 5 — Run

**One command (Windows PowerShell)** — starts Ollama + n8n gateway + backend:
```powershell
scripts\start.ps1
```
It starts Ollama if needed, brings up the n8n gateway in Docker (auto-importing the
6 flows on first run), then launches the backend. Ctrl+C stops the backend;
`scripts\stop.ps1` stops the gateway.

**Or run the backend directly** (n8n optional — see below):
```bash
uvicorn backend.main:app --reload --port 8000
```
Open **http://localhost:8000** — the backend serves the frontend (single origin, no CORS setup).

### n8n gateway (for live hotels + flights)
Hotels (Apify) and flights (Aviationstack) are served by the n8n gateway. It runs in
Docker on port **5679** (so it coexists with any local n8n on 5678):
```powershell
copy n8n\.env.n8n.example n8n\.env.n8n   # then fill in your keys
scripts\setup-n8n.ps1                    # one-time: import + activate the 6 flows
docker compose up -d n8n                 # start it (auto-restarts on reboot)
```
With the gateway down the app still works — those domains degrade to the in-process
fallback (which is empty for hotels/flights unless `TRAVELPAYOUTS_TOKEN` is set).

---

## ✅ Verify
```bash
curl http://localhost:8000/health          # {"status":"healthy", ...}
curl http://localhost:8000/health/ready     # {"ready": true}  (needs Ollama up)

curl "http://localhost:8000/tools/places?city=Tokyo&limit=5"
curl "http://localhost:8000/tools/restaurants?city=Tokyo&dietary=vegetarian"
curl "http://localhost:8000/tools/hotels?city=Tokyo&check_in=2025-06-15&check_out=2025-06-18"
curl "http://localhost:8000/tools/flights?origin=Mumbai&destination=Tokyo&depart_date=2025-06-15"
```
API docs (dev): **http://localhost:8000/docs**

---

## 🧪 Tests
```bash
pytest
```
Covers the health endpoints, the in-memory cache, the tool registry, the RAG
retriever contract, the itinerary validator/cost logic, each live-data tool
(with mocked HTTP + graceful degradation), and a **full parallel-graph run** that
verifies the concurrent workers merge without a state collision.

---

## 📁 Project Structure
```
ai-travel-planner/
├── backend/
│   ├── main.py                 # FastAPI app; serves frontend + registers routers
│   ├── config.py               # pydantic-settings (.env) — all API keys
│   ├── routers/                # health, chat (SSE), itinerary (SSE), tools, memory
│   ├── cache/ttl_cache.py      # in-memory TTL cache
│   ├── rag/                    # chat RAG: ingest.py, retriever.py (FAISS), chain.py
│   ├── tools/                  # live-data tools (places, restaurants, hotels,
│   │                           #   flights, weather, currency, events)
│   ├── integrations/           # n8n gateway: n8n_client.py
│   ├── memory/                 # SQLite sessions + entity + summary memory
│   └── agents/                 # itinerary pipeline
│       ├── state.py            # shared state (agent_log uses an add-reducer)
│       ├── tool_schemas.py     # get_dynamic_travel_intel + per-flow tool schemas
│       ├── orchestrator.py     # rule-based dispatch
│       ├── intel.py            # dynamic_intel: 6 modular n8n flows + per-flow fallback
│       ├── workers.py          # in-process tool-fetch workers (fallback)
│       ├── weather_agent.py    # weather worker
│       ├── planner_agent.py    # LLM day-by-day planner (grounded in live data)
│       ├── validator.py        # one-shot checks + cost breakdown
│       └── supervisor.py       # LangGraph graph + pipeline runner
├── docs/n8n_workflow.md        # 6 modular n8n flows spec
├── n8n/flows/                  # importable per-tool n8n workflows
├── docker-compose.yml          # n8n gateway (Docker, port 5679, auto-restart)
├── scripts/                    # start.ps1 / stop.ps1 / setup-n8n.ps1
├── frontend/                   # static HTML/CSS/JS (index, chat, itinerary)
├── data/knowledge_base/        # city guide markdown (chat RAG only)
├── vector_store/               # FAISS index (generated; git-ignored)
├── database/                   # SQLite sessions.db (git-ignored)
├── tests/                      # pytest suite
├── requirements.txt
└── README.md
```

---

## 🔑 API Keys
All keys are free-tier and optional (blank = that tool degrades gracefully). See
`.env.example` for signup URLs:
`OPENTRIPMAP_API_KEY`, `GEOAPIFY_API_KEY`, `APIFY_TOKEN`, `AVIATIONSTACK_KEY`,
`TICKETMASTER_API_KEY`. Weather and currency need no key.

Flights need an origin: set the user's home city in chat (e.g. "I live in Mumbai")
and it is stored in memory and reused as the flight origin.

### n8n gateway (optional)
To route itinerary data through n8n, set `N8N_ENABLED=true` and
`N8N_BASE_URL=http://localhost:5678/webhook` in `.env`, then import the six modular
flows from [`n8n/flows/`](n8n/flows) (spec: [`docs/n8n_workflow.md`](docs/n8n_workflow.md)).
Left disabled, the pipeline uses the in-process tools and runs fully offline. Each flow's
response mirrors the matching `backend/tools/` dataclass, so the planner/validator are
unchanged whether data comes from n8n or the in-process fallback.

---

## 🐛 Troubleshooting
**`ollama: command not found`** → install from https://ollama.com/download, then `ollama serve`.

**`rag_index_missing` on startup** → run `python -m backend.rag.ingest` (only affects chat RAG).

**A tool returns "estimated" data** → add its free API key to `.env` (see the table above).

**First itinerary/chat is slow** → llama3.2 + the embed model load on first use; later requests are faster. Give it ≥8GB RAM.

**Frontend can't reach the backend** → run uvicorn on port 8000 and open `http://localhost:8000`.

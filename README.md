# ✈️ AI Travel Planner

A **local-first** AI travel planner. The LLM (**Ollama · llama3.2**) and embeddings
(**nomic-embed-text**) run on your machine; a **FastAPI** backend serves a hand-built
HTML/CSS/JS frontend and orchestrates real-data travel tools.

Two experiences:

1. **Chat concierge** — streaming chat grounded in a curated city-guide knowledge
   base (**RAG / FAISS**) plus your remembered preferences.
2. **Itinerary builder** — a small **multi-agent** pipeline that gathers **live data**
   (attractions, restaurants, hotels, flights, weather) in parallel and composes a
   day-by-day plan.

> **Hybrid data model:** the *chat* path uses RAG over local city guides; the
> *itinerary* path uses live APIs (no markdown guides needed).

---

## 🏗️ Architecture

```
Browser (static HTML/CSS/JS)
        │            served by FastAPI at http://localhost:8000
        ▼
   FastAPI backend  ──►  Ollama (llama3.2 + nomic-embed-text)
        │
        ├── Chat:      RAG (FAISS top-k over city guides) + SQLite memory
        ├── Itinerary: LangGraph → n8n gateway (get_dynamic_travel_intel)
        │              with in-process tool fallback (below)
        └── Tools:     OpenTripMap · Geoapify · Hotellook · Travelpayouts
                       · Open-Meteo · Frankfurter · Ticketmaster
```

**Itinerary pipeline — n8n gateway data-gathering, then plan + validate:**

```
gather → orchestrator → dynamic_intel → planner (LLM, day-by-day streaming) → validate
                              │  primary:  POST N8N_TRAVEL_WEBHOOK_URL  (get_dynamic_travel_intel)
                              └  fallback: run in-process tools concurrently (offline-capable)
```

- **n8n as a Tool Orchestration Gateway** — one webhook fans out (inside n8n) to
  flights / hotels+places / a scraper / weather+FX, and returns one consolidated JSON.
  See [`docs/n8n_workflow.md`](docs/n8n_workflow.md) and the importable skeleton
  [`n8n/travel_intel_workflow.json`](n8n/travel_intel_workflow.json).
- **Deterministic call** — the pipeline builds the params (destination, dates, budget,
  interests, origin from `home_city`) and POSTs directly (timeout + exponential
  backoff). The tool-calling JSON schema lives in `backend/agents/tool_schemas.py`.
- **Automatic fallback** — when `N8N_ENABLED=false` or the webhook is unreachable,
  `dynamic_intel` runs the in-process tools concurrently instead, so the app works
  fully offline. n8n fills the *same* state keys the tools do, so the planner,
  validator and frontend are unchanged.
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
| Hotels/lodging | Hotellook (Travelpayouts) | `TRAVELPAYOUTS_TOKEN` | ✅ |
| Flights | Travelpayouts / Aviasales | `TRAVELPAYOUTS_TOKEN` | ✅ |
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
# The app runs with zero keys — those tools just return estimated data.
```

### 4 — Build the chat RAG index (one-time; rerun when guides change)
```bash
python -m backend.rag.ingest
```

### 5 — Run
```bash
uvicorn backend.main:app --reload --port 8000
```
Open **http://localhost:8000** — the backend serves the frontend (single origin, no CORS setup).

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
│   ├── integrations/           # n8n gateway: n8n_client.py, n8n_mock.py
│   ├── memory/                 # SQLite sessions + entity + summary memory
│   └── agents/                 # itinerary pipeline
│       ├── state.py            # shared state (agent_log uses an add-reducer)
│       ├── tool_schemas.py     # get_dynamic_travel_intel function-calling schema
│       ├── orchestrator.py     # rule-based dispatch
│       ├── intel.py            # dynamic_intel: n8n gateway + in-process fallback
│       ├── workers.py          # in-process tool-fetch workers (fallback)
│       ├── weather_agent.py    # weather worker
│       ├── planner_agent.py    # LLM day-by-day planner (grounded in live data)
│       ├── validator.py        # one-shot checks + cost breakdown
│       └── supervisor.py       # LangGraph graph + pipeline runner
├── docs/n8n_workflow.md        # n8n workflow spec + samples/
├── n8n/travel_intel_workflow.json  # importable n8n skeleton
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
`OPENTRIPMAP_API_KEY`, `GEOAPIFY_API_KEY`, `TRAVELPAYOUTS_TOKEN` (+`_MARKER`),
`TICKETMASTER_API_KEY`. Weather and currency need no key.

Flights need an origin: set the user's home city in chat (e.g. "I live in Mumbai")
and it is stored in memory and reused as the flight origin.

### n8n gateway (optional)
To route itinerary data through n8n instead of the in-process tools, set
`N8N_ENABLED=true` and `N8N_TRAVEL_WEBHOOK_URL=<your webhook>` in `.env`, then build
the workflow from [`docs/n8n_workflow.md`](docs/n8n_workflow.md) (importable skeleton:
[`n8n/travel_intel_workflow.json`](n8n/travel_intel_workflow.json)). Left disabled,
the pipeline uses the in-process tools and runs fully offline. The expected webhook
response is documented and sampled in
[`docs/samples/n8n_travel_intel.sample.json`](docs/samples/n8n_travel_intel.sample.json).

---

## 🐛 Troubleshooting
**`ollama: command not found`** → install from https://ollama.com/download, then `ollama serve`.

**`rag_index_missing` on startup** → run `python -m backend.rag.ingest` (only affects chat RAG).

**A tool returns "estimated" data** → add its free API key to `.env` (see the table above).

**First itinerary/chat is slow** → llama3.2 + the embed model load on first use; later requests are faster. Give it ≥8GB RAM.

**Frontend can't reach the backend** → run uvicorn on port 8000 and open `http://localhost:8000`.

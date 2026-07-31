# n8n Modular Travel Flows

n8n is the **Tool Orchestration Gateway**. Instead of one mega-workflow, each data
domain is its **own workflow with its own webhook** under a single base URL
(default `http://localhost:5678/webhook`). This makes each tool independently
importable, testable, and — for the chat concierge — individually callable by the LLM.

Importable skeletons live in [`n8n/flows/`](../n8n/flows). Import each, attach the
listed credential, activate, and the backend will use them.

## How the backend uses these flows

- **Itinerary** (`/itinerary/generate`): the `dynamic_intel` node
  (`backend/agents/intel.py`) calls the **six flows concurrently** and maps each
  response onto the itinerary state. If a flow's webhook is disabled/unreachable,
  **that one domain falls back to its in-process tool** — a missing n8n or a single
  broken flow never sinks the plan.
- **Chat** (`/chat`): a **deterministic router** (`backend/rag/live_router.py`) detects
  the destination (session memory, else a geocoding-validated candidate — any city) and
  the intent (food / stays / flights / weather / events / attractions), calls the
  matching flows concurrently (reusing the itinerary domain functions, so it shares the
  flights cache + graceful fallback), and grounds llama3.2 on the live result. The
  curated RAG city guides are the **marked fallback**. The endpoint emits `status`
  (tools in use) and `disclaimer` (served from offline fallback) SSE frames.
  `FLOW_TOOL_SCHEMAS` remains available for future LLM tool-binding.
- **Flights caching**: `get_flights` (Aviationstack, 100 req/month free) results are
  cached via the in-memory TTL cache (`flights_cache_ttl_s`, default 24h), shared by
  chat + itinerary, so the quota is protected. On a cache hit the domain source is
  reported as `n8n-cached`.
- **Config**: set `N8N_ENABLED=true` and `N8N_BASE_URL=http://localhost:5678/webhook`
  (this repo uses `:5679` when running n8n in Docker alongside a local n8n). Set
  `CHAT_USE_N8N=false` to keep chat on RAG-only. Leave n8n disabled to run fully
  offline on the in-process tools.

## Shared request body (every flow)

All flows receive the same POST JSON (built by `TravelIntelParams`):

```json
{
  "destination": "Tokyo",
  "origin": "Mumbai",
  "travel_dates": { "start": "2026-04-10", "end": "2026-04-14" },
  "budget_currency": "USD",
  "interests": ["food", "culture"]
}
```

Read inside a flow via `$('Webhook Trigger').first().json.body ?? $('Webhook Trigger').first().json`.

## The six flows

| Flow (webhook path) | Free source | Response key(s) | Backend state key | Credential |
|---|---|---|---|---|
| `get_places` | OpenTripMap (geocode via Open-Meteo) | `places[]` | `places_data` | OpenTripMap apikey |
| `get_food` | Geoapify Places | `restaurants[]` | `food_data` | Geoapify apiKey |
| `get_stays` | **Apify** Google Hotels | `hotels[]` | `lodging_data` | Apify token |
| `get_flights` | **Aviationstack** live schedules | `flights{}` | `flights_data` | Aviationstack access_key |
| `get_logistics` | Open-Meteo + Frankfurter + Ticketmaster | `weather[]`, `events[]`, `fx{}` | `weather_data`, `events_data` | Ticketmaster apikey (weather/FX keyless) |
| `scrape_intel` | **Apify** run-sync | `intel_md`, `events[]` | `intel_md` (+ events) | Apify token (Bearer) |

Each flow returns `destination`, `generated_at`, `source`, plus its data key(s). Item
field names must match [`docs/samples/n8n_travel_intel.sample.json`](samples/n8n_travel_intel.sample.json)
(e.g. a place = `{name, category, area, lat, lng, description, est_cost_usd, duration_hours, xid}`).

## Per-flow node structure

Every flow follows: **Webhook Trigger → HTTP Request(s) → Code (normalize) → Respond to Webhook**
(`responseMode: responseNode`).

- **get_places / get_food** — geocode the city (Open-Meteo geocoding), then call the
  provider by lat/lng, then normalize to the item shape (guard every field with
  `?? default`; OSM data is sparse).
- **get_stays** — Apify Google Hotels `run-sync-get-dataset-items` → parse
  `properties[]`; normalize + sort by price.
- **get_flights** — city→IATA map, then Aviationstack `/v1/flights?dep_iata&arr_iata`;
  returns **real airlines, flight numbers & durations** (live schedules). Ticket prices
  are not sold by this API, so fares are **duration-based estimates** (clearly noted).
  Free tier = 100 req/month, so it degrades to the backend fallback when quota is hit.
- **get_logistics** — three parallel HTTP branches (weather / FX / events) into one
  Code node; map WMO weathercode → condition + emoji.
- **scrape_intel** — Apify `POST /v2/acts/{ACTOR_ID}/run-sync-get-dataset-items`
  (header `Authorization: Bearer <APIFY_TOKEN>`), then strip dataset items to clean
  Markdown. Swap the actor to Reddit / Tripadvisor / Google-Maps-reviews as desired.

## Apify (the scraper) — quick reference

- Endpoint: `POST https://api.apify.com/v2/acts/{ACTOR_ID}/run-sync-get-dataset-items`
- Auth: header `Authorization: Bearer <APIFY_TOKEN>` (n8n credential).
- Example actor: `compass~crawler-google-places`; input e.g.
  `{"searchStringsArray":["best food and hidden spots in {destination}"],"maxCrawledPlacesPerSearch":5}`.
- Free tier: ~$5/mo credits, no card. Returns dataset items directly (5-min sync cap).

## Testing a flow directly

```bash
curl -X POST http://localhost:5678/webhook/get_places \
  -H "Content-Type: application/json" \
  -d '{"destination":"Tokyo","travel_dates":{"start":"2026-04-10","end":"2026-04-14"},"interests":["culture"]}'
```

## Offline / no credentials

With `N8N_ENABLED=false` (default) the backend never calls n8n — each domain uses its
in-process tool, and those degrade to estimated data when their own API keys are
absent. So the app always produces an itinerary. The canonical aggregate response
contract is also captured in
[`docs/samples/n8n_travel_intel.sample.json`](samples/n8n_travel_intel.sample.json)
and `backend/integrations/n8n_mock.py`.

> The earlier single-webhook workflow (`n8n/travel_intel_workflow.json`) remains as a
> legacy all-in-one alternative; the modular flows above are the current design.

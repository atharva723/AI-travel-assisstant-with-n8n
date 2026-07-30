# n8n Travel Intel Workflow

## Overview

n8n acts as the **Tool Orchestration Gateway** for dynamic travel intelligence. The backend makes a deterministic call to one webhook, `get_dynamic_travel_intel`, and expects one consolidated JSON response. If n8n is not configured or is disabled, the backend keeps working through its in-process tools and offline mock fallback.

The import file at `n8n\travel_intel_workflow.json` is a starting skeleton: import it into n8n, attach credentials, and replace placeholder URLs/parsing with real provider calls.

## Request schema

The Webhook Trigger receives a JSON body matching `TravelIntelParams`:

```json
{
  "destination": "Tokyo",
  "origin": "Mumbai",
  "travel_dates": { "start": "2026-04-10", "end": "2026-04-14" },
  "budget_currency": "USD",
  "interests": ["food", "culture"]
}
```

| Field | Type | Description |
| --- | --- | --- |
| `destination` | string | Destination city or region to research. |
| `origin` | string or null | Origin city for flight search; may be absent/null when flights are not needed. |
| `travel_dates.start` | string | ISO date for trip start. |
| `travel_dates.end` | string | ISO date for trip end. |
| `budget_currency` | string | Desired budget currency, e.g. `USD`. |
| `interests` | array[string] | Traveler interests used to bias places, food, events, and scraper queries. |

## Response schema

The final Merge/Code node must return one object with the exact field names used by `docs\samples\n8n_travel_intel.sample.json` and `backend\integrations\n8n_mock.py`.

| Response field | Backend state key | Description |
| --- | --- | --- |
| `destination` | metadata | Echoes the requested destination. |
| `origin` | metadata | Echoes the requested origin, or null/empty when unavailable. |
| `generated_at` | metadata | ISO timestamp when the n8n response was assembled. |
| `source` | metadata | Source label such as `n8n`, `mock`, or a provider summary. |
| `places` | `places_data` | Attraction/place items. Each item uses `name`, `category`, `area`, `lat`, `lng`, `description`, `est_cost_usd`, `duration_hours`, `xid`. |
| `restaurants` | `food_data` | Restaurant items. Each item uses `name`, `cuisine`, `area`, `lat`, `lng`, `price_level`, `est_cost_usd`, `rating`, `dietary_tags`, `fsq_id`. |
| `hotels` | `lodging_data` | Hotel items. Each item uses `name`, `area`, `price_per_night_usd`, `stars`, `rating`, `lat`, `lng`, `hotel_id`. |
| `flights` | `flights_data` | Flight result object using `origin`, `destination`, `origin_iata`, `destination_iata`, `currency`, `cheapest_price`, `offers`, `note`; each `offers` item uses `price`, `airline`, `depart_date`, `return_date`, `transfers`, `flight_number`, `deep_link`. |
| `events` | `events_data` | Event items. Each item uses `name`, `date`, `time`, `venue`, `area`, `city`, `category`, `genre`, `price_min_usd`. |
| `weather` | `weather_data` | Daily forecast items. Each item uses `day_number`, `date`, `temp_max_c`, `temp_min_c`, `condition`, `emoji`, `precipitation_prob`, `uv_index`, `is_rainy`, `is_hot`, `planner_note`. |
| `budget` | optional | Optional budget estimate using `currency`, `low`, `mid`, `high`, `breakdown`; `breakdown` uses `accommodation`, `food`, `activities`, `flights`. |
| `intel_md` | optional | Optional Markdown destination intelligence from scraper/LLM-style enrichment. |

## Node-by-node structure

### Node 1 — Webhook Trigger

- Type: Webhook Trigger.
- Method: `POST`.
- Path: `/webhook/travel-intel` or a named equivalent such as `get_dynamic_travel_intel`.
- Response mode: respond through a dedicated **Respond to Webhook** node.
- Input: the raw request JSON above. Every downstream branch reads from the webhook item.

### Node 2 — Parallel branches

All branches read the Webhook Trigger JSON and run independently.

#### Branch A — Flights

- Node: HTTP Request to SerpAPI Google Flights engine or Amadeus.
- Parameters: map `origin`, `destination`, `travel_dates.start`, `travel_dates.end`, and `budget_currency` into provider query parameters.
- Output mapping target: `flights`.
- Normalise provider offers into `origin`, `destination`, `origin_iata`, `destination_iata`, `currency`, `cheapest_price`, `offers`, and `note`; each offer should include `price`, `airline`, `depart_date`, `return_date`, `transfers`, `flight_number`, `deep_link`.

#### Branch B — Hotels & Places

- Node(s): HTTP Request to Google Places API text search and place details.
- Queries: attractions for `destination` and top hotels in `destination`; include `interests` terms when useful.
- Output mapping targets: `places` and `hotels`.
- Normalise attractions into `name`, `category`, `area`, `lat`, `lng`, `description`, `est_cost_usd`, `duration_hours`, `xid`.
- Normalise hotels into `name`, `area`, `price_per_night_usd`, `stars`, `rating`, `lat`, `lng`, `hotel_id`.

#### Branch C — Dynamic Scraper

- Node: HTTP Request to Firecrawl or ScrapingBee.
- Example query: `Top hidden spots in {destination} 2026 / best food reddit`.
- Processing: strip HTML, remove boilerplate, and keep clean Markdown.
- Output mapping targets: `intel_md`; optionally extract `events`.
- If extracting events, normalise each event into `name`, `date`, `time`, `venue`, `area`, `city`, `category`, `genre`, `price_min_usd`.

#### Branch D — Logistics & Budget

- Nodes: HTTP Request to OpenWeatherMap for forecast and ExchangeRate-API/Fixer for FX rates.
- Parameters: map `destination`, `travel_dates.start`, `travel_dates.end`, and `budget_currency`.
- Output mapping targets: `weather` and FX data for `budget`.
- Normalise weather days into `day_number`, `date`, `temp_max_c`, `temp_min_c`, `condition`, `emoji`, `precipitation_prob`, `uv_index`, `is_rainy`, `is_hot`, `planner_note`.

### Node 3 — Code / Merge (JavaScript)

The Code node waits for all branch outputs, normalises each provider's raw JSON into the exact sample item shapes, computes `budget`, and assembles one consolidated object.

Representative JavaScript consolidation pattern:

```javascript
const request = $('Webhook Trigger').first().json.body ?? $('Webhook Trigger').first().json;
const nights = Math.max(
  1,
  Math.ceil((new Date(request.travel_dates.end) - new Date(request.travel_dates.start)) / 86400000)
);

// In the real workflow, replace these placeholders with parsed provider payloads:
const flightsRaw = $('Flights HTTP').first().json;
const placesRaw = $('Places HTTP').first().json;
const scraperRaw = $('Dynamic Scraper HTTP').first().json;
const weatherRaw = $('Weather HTTP').first().json;
const fxRaw = $('FX HTTP').first().json;

const places = (placesRaw.places ?? []).map((p, i) => ({
  name: p.name ?? '',
  category: p.category ?? 'attraction',
  area: p.area ?? '',
  lat: Number(p.lat ?? 0),
  lng: Number(p.lng ?? 0),
  description: p.description ?? '',
  est_cost_usd: Number(p.est_cost_usd ?? 0),
  duration_hours: Number(p.duration_hours ?? 1.5),
  xid: p.xid ?? `place_${i}`,
}));

const restaurants = (placesRaw.restaurants ?? []).map((r, i) => ({
  name: r.name ?? '',
  cuisine: r.cuisine ?? 'local',
  area: r.area ?? '',
  lat: Number(r.lat ?? 0),
  lng: Number(r.lng ?? 0),
  price_level: Number(r.price_level ?? 2),
  est_cost_usd: Number(r.est_cost_usd ?? 25),
  rating: Number(r.rating ?? 0),
  dietary_tags: r.dietary_tags ?? [],
  fsq_id: r.fsq_id ?? `restaurant_${i}`,
}));

const hotels = (placesRaw.hotels ?? []).map((h, i) => ({
  name: h.name ?? '',
  area: h.area ?? '',
  price_per_night_usd: Number(h.price_per_night_usd ?? 100),
  stars: Number(h.stars ?? 0),
  rating: Number(h.rating ?? 0),
  lat: Number(h.lat ?? 0),
  lng: Number(h.lng ?? 0),
  hotel_id: h.hotel_id ?? `hotel_${i}`,
}));

const offers = (flightsRaw.offers ?? []).map((f) => ({
  price: Number(f.price ?? 0),
  airline: f.airline ?? '',
  depart_date: f.depart_date ?? request.travel_dates.start,
  return_date: f.return_date ?? request.travel_dates.end,
  transfers: Number(f.transfers ?? 0),
  flight_number: f.flight_number ?? '',
  deep_link: f.deep_link ?? '',
}));

const flights = {
  origin: request.origin ?? '',
  destination: request.destination,
  origin_iata: flightsRaw.origin_iata ?? '',
  destination_iata: flightsRaw.destination_iata ?? '',
  currency: (request.budget_currency ?? 'USD').toLowerCase(),
  cheapest_price: Number(flightsRaw.cheapest_price ?? offers[0]?.price ?? 0),
  offers,
  note: flightsRaw.note ?? '',
};

const weather = (weatherRaw.days ?? []).map((d, i) => ({
  day_number: Number(d.day_number ?? i + 1),
  date: d.date ?? request.travel_dates.start,
  temp_max_c: Number(d.temp_max_c ?? 0),
  temp_min_c: Number(d.temp_min_c ?? 0),
  condition: d.condition ?? '',
  emoji: d.emoji ?? '',
  precipitation_prob: Number(d.precipitation_prob ?? 0),
  uv_index: Number(d.uv_index ?? 0),
  is_rainy: Boolean(d.is_rainy),
  is_hot: Boolean(d.is_hot),
  planner_note: d.planner_note ?? '',
}));

const events = (scraperRaw.events ?? []).map((e) => ({
  name: e.name ?? '',
  date: e.date ?? request.travel_dates.start,
  time: e.time ?? '',
  venue: e.venue ?? '',
  area: e.area ?? '',
  city: e.city ?? request.destination,
  category: e.category ?? 'event',
  genre: e.genre ?? '',
  price_min_usd: Number(e.price_min_usd ?? 0),
}));

const hotelAvg = hotels.length
  ? hotels.reduce((sum, h) => sum + h.price_per_night_usd, 0) / hotels.length
  : 100;
const flightPrice = flights.cheapest_price || 0;
const fxRate = Number(fxRaw.rate ?? 1);
const midUsd = hotelAvg * nights + 40 * nights + 30 * nights + flightPrice;
const convert = (amount) => Math.round(amount * fxRate * 100) / 100;

const budget = {
  currency: request.budget_currency ?? 'USD',
  low: convert(midUsd * 0.75),
  mid: convert(midUsd),
  high: convert(midUsd * 1.4),
  breakdown: {
    accommodation: convert(hotelAvg * nights),
    food: convert(40 * nights),
    activities: convert(30 * nights),
    flights: convert(flightPrice),
  },
};

return [{
  json: {
    destination: request.destination,
    origin: request.origin ?? null,
    generated_at: new Date().toISOString(),
    source: 'n8n',
    places,
    restaurants,
    hotels,
    flights,
    events,
    weather,
    budget,
    intel_md: scraperRaw.intel_md ?? '',
  },
}];
```

### Node 4 — Respond to Webhook

- Type: Respond to Webhook.
- Response body: the single consolidated JSON from the Code / Merge node.
- Status code: `200`.
- Content type: JSON.

## Credentials & env

Configure these credentials in n8n as needed:

- SerpAPI key, or Amadeus client credentials, for Branch A flights.
- Google Places API key for Branch B attractions, restaurants, and hotels.
- Firecrawl key, or ScrapingBee key, for Branch C dynamic scraping.
- OpenWeatherMap key for Branch D weather.
- ExchangeRate-API key or Fixer key for Branch D FX conversion.

All credentials are optional for local development because the backend falls back to in-process tools and the mock payload when the webhook is unset or disabled.

## Test offline

Use `docs\samples\n8n_travel_intel.sample.json` as the canonical offline response example. When `N8N_ENABLED=false`, the backend uses the in-process path/mock contract instead of requiring a live n8n webhook, so the app can be tested without external provider credentials.

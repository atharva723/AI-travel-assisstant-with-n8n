"""
backend/agents/intel.py
------------------------
`dynamic_intel_node` — itinerary data-gathering across SIX modular n8n flows.

Per domain the node:
  1. calls its n8n flow (get_places, get_food, get_stays, get_flights,
     get_logistics, scrape_intel), and
  2. uses that data when NON-EMPTY, otherwise falls back to the in-process tool.

So a disabled/unreachable/erroring flow AND a flow that returns valid-but-empty
JSON both fall back — the itinerary always gets usable data. All six run
concurrently and map onto the SAME ItineraryState keys the workers used, so the
planner, validator, SSE contract and frontend are unchanged.

`intel_source` reports whether any domain was served by n8n.
"""

import asyncio

import structlog

from backend.agents.state import ItineraryState, logline
from backend.agents.tool_schemas import build_params_from_state

logger = structlog.get_logger(__name__)


async def _flow_json(flow: str, body: dict):
    """Call an n8n flow; return its JSON dict or None on any failure/disabled."""
    from backend.integrations.n8n_client import call_flow
    try:
        return await call_flow(flow, body)
    except Exception as exc:
        logger.info("flow_unavailable", flow=flow, reason=str(exc))
        return None


def _cache_key(flow: str, body: dict) -> str:
    """Stable per-flow cache key from the request body."""
    td = body.get("travel_dates") or {}
    parts = [
        flow,
        str(body.get("destination") or "").strip().lower(),
        str(body.get("origin") or "").strip().lower(),
        str(td.get("start") or "").strip(),
        str(td.get("end") or "").strip(),
        ",".join(sorted(body.get("interests") or [])),
    ]
    return "intel:" + ":".join(parts)


async def _cached_flow_json(flow: str, body: dict, ttl: int, is_useful):
    """
    Cache-wrapped n8n flow call. Returns (data, from_cache).

    A cache HIT short-circuits the network call (protecting Apify/Geoapify/
    OpenTripMap/Aviationstack quotas). A fresh result is stored only when
    `is_useful(data)` is truthy, so empty/failed responses aren't cached and can
    fall back to the in-process tool on the next request.
    """
    from backend.cache.ttl_cache import get_cache

    cache = await get_cache()
    key = _cache_key(flow, body)

    hit = await cache.get(key)
    if hit is not None:
        return hit, True

    data = await _flow_json(flow, body)
    if data and is_useful(data):
        await cache.set(key, data, ttl=ttl)
    return data, False


def _ttl_general() -> int:
    from backend.config import get_settings
    return get_settings().n8n_cache_ttl_s


def _ttl_flights() -> int:
    from backend.config import get_settings
    return get_settings().flights_cache_ttl_s


# ── Per-domain: prefer non-empty n8n data, else the in-process worker ──────────

async def _places(state, body):
    data, from_cache = await _cached_flow_json(
        "get_places", body, _ttl_general(), lambda d: bool(d.get("places"))
    )
    places = list((data or {}).get("places") or [])
    if places:
        return {"places_data": places}, ("n8n-cached" if from_cache else "n8n")
    from backend.agents.workers import places_worker
    out = await places_worker(state)
    return {"places_data": out.get("places_data", [])}, "fallback"


async def _food(state, body):
    data, from_cache = await _cached_flow_json(
        "get_food", body, _ttl_general(), lambda d: bool(d.get("restaurants"))
    )
    food = list((data or {}).get("restaurants") or [])
    if food:
        return {"food_data": food}, ("n8n-cached" if from_cache else "n8n")
    from backend.agents.workers import food_worker
    out = await food_worker(state)
    return {"food_data": out.get("food_data", [])}, "fallback"


async def _stays(state, body):
    data, from_cache = await _cached_flow_json(
        "get_stays", body, _ttl_general(), lambda d: bool(d.get("hotels"))
    )
    hotels = list((data or {}).get("hotels") or [])
    if hotels:
        return {"lodging_data": hotels}, ("n8n-cached" if from_cache else "n8n")
    from backend.agents.workers import lodging_worker
    out = await lodging_worker(state)
    return {"lodging_data": out.get("lodging_data", [])}, "fallback"


async def _flights(state, body):
    data, from_cache = await _cached_flow_json(
        "get_flights", body, _ttl_flights(),
        lambda d: bool((d.get("flights") or {}).get("offers")),
    )
    flights = dict((data or {}).get("flights") or {})
    if flights.get("offers"):
        return {"flights_data": flights}, ("n8n-cached" if from_cache else "n8n")
    from backend.agents.workers import flights_worker
    out = await flights_worker(state)
    return {"flights_data": out.get("flights_data", {})}, "fallback"


async def _logistics(state, body):
    """Weather + events — n8n get_logistics, else weather + events workers."""
    data, from_cache = await _cached_flow_json(
        "get_logistics", body, _ttl_general(), lambda d: bool(d.get("weather"))
    )
    weather = list((data or {}).get("weather") or [])
    events  = list((data or {}).get("events") or [])
    if weather:
        return {"weather_data": weather, "events_data": events}, ("n8n-cached" if from_cache else "n8n")
    from backend.agents.weather_agent import weather_agent_node
    from backend.agents.workers import events_worker
    w, e = await asyncio.gather(weather_agent_node(state), events_worker(state))
    return {
        "weather_data": w.get("weather_data", []),
        "events_data":  events or e.get("events_data", []),
    }, "fallback"


async def _scrape(state, body):
    """Apify scrape enhancement — n8n scrape_intel only (no in-process equivalent)."""
    data, from_cache = await _cached_flow_json(
        "scrape_intel", body, _ttl_general(), lambda d: bool(d.get("intel_md"))
    )
    md = str((data or {}).get("intel_md") or "")
    out = {"intel_md": md}
    if (data or {}).get("events"):
        out["scrape_events"] = list(data["events"])
    src = ("n8n-cached" if (from_cache and md) else ("n8n" if md else "skip"))
    return out, src


_DOMAINS = [
    ("places",    _places),
    ("food",      _food),
    ("stays",     _stays),
    ("flights",   _flights),
    ("logistics", _logistics),
    ("scrape",    _scrape),
]


# ── The node ───────────────────────────────────────────────────────────────────

async def dynamic_intel_node(state: ItineraryState) -> ItineraryState:
    agent  = "DynamicIntel"
    params = build_params_from_state(state)
    body   = params.model_dump()
    logs   = [logline(agent, f"gathering intel for {params.destination} via 6 modular flows")]

    results = await asyncio.gather(
        *(fn(state, body) for _, fn in _DOMAINS),
        return_exceptions=True,
    )

    merged: dict = {
        "places_data": [], "food_data": [], "lodging_data": [],
        "flights_data": {}, "events_data": [], "weather_data": [],
        "intel_md": "",
    }
    sources: dict[str, str] = {}

    for (name, _), res in zip(_DOMAINS, results):
        if isinstance(res, Exception):
            logger.warning("intel_domain_error", domain=name, error=str(res))
            sources[name] = "error"
            continue
        data, src = res
        extra_events = data.pop("scrape_events", None)
        merged.update({k: v for k, v in data.items() if k in merged})
        if extra_events and not merged["events_data"]:
            merged["events_data"] = list(extra_events)
        sources[name] = src

    n8n_count = sum(1 for v in sources.values() if v in ("n8n", "n8n-cached"))
    merged["intel_source"] = "n8n" if n8n_count else "in-process fallback"

    # ── Tool transparency: surface which live tools ran vs fell back ───────────
    _ICON = {"n8n": "live", "n8n-cached": "live (cached)", "fallback": "offline fallback",
             "skip": "skipped", "error": "error"}
    _LABEL = {"places": "Attractions", "food": "Restaurants", "stays": "Hotels",
              "flights": "Flights", "logistics": "Weather/Events", "scrape": "Web intel"}
    status_bits = [f"{_LABEL.get(n, n)}: {_ICON.get(sources.get(n, 'skip'), sources.get(n, ''))}"
                   for n, _ in _DOMAINS]
    logs.append(logline(agent, "live tools — " + " · ".join(status_bits)))
    for name, _ in _DOMAINS:
        if sources.get(name) == "fallback":
            logs.append(logline(
                agent,
                f"⚠️ Live '{_LABEL.get(name, name)}' service is unavailable — "
                f"showing a relevant offline result instead.",
            ))

    logs.append(logline(
        agent,
        f"gathered — {len(merged['places_data'])} places, {len(merged['food_data'])} food, "
        f"{len(merged['lodging_data'])} hotels, {len(merged['weather_data'])} weather days "
        f"({n8n_count}/{len(_DOMAINS)} via n8n)",
    ))
    merged["agent_log"] = logs
    return merged

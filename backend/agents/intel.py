"""
backend/agents/intel.py
------------------------
`dynamic_intel_node` — the single itinerary data-gathering node that replaces the
old 5-way worker fan-out.

Primary path:   POST the trip params to the n8n gateway (`get_dynamic_travel_intel`)
                and map the consolidated JSON onto ItineraryState.
Fallback path:  when n8n is disabled/unset/unreachable, run the existing in-process
                worker tools concurrently (they degrade gracefully on their own), so
                the pipeline always produces data — fully offline capable.

Either way this node fills the SAME state keys the workers used to
(places_data / food_data / lodging_data / flights_data / events_data / weather_data),
so the planner, validator, SSE contract and frontend are unchanged.
"""

import asyncio

import structlog

from backend.agents.state import ItineraryState, logline
from backend.agents.tool_schemas import build_params_from_state

logger = structlog.get_logger(__name__)


# ── Map a consolidated n8n payload onto ItineraryState keys ────────────────────

def _map_payload(payload: dict) -> dict:
    """Translate the n8n consolidated JSON into ItineraryState data keys."""
    return {
        "places_data":  list(payload.get("places") or []),
        "food_data":    list(payload.get("restaurants") or []),
        "lodging_data": list(payload.get("hotels") or []),
        "flights_data": dict(payload.get("flights") or {}),
        "events_data":  list(payload.get("events") or []),
        "weather_data": list(payload.get("weather") or []),
        "intel_md":     str(payload.get("intel_md") or ""),
        "intel_budget": dict(payload.get("budget") or {}),
    }


# ── Fallback: run the in-process workers concurrently ──────────────────────────

async def _run_workers_fallback(state: ItineraryState) -> dict:
    """
    Run the existing worker tools concurrently and merge their partial outputs.
    Each worker returns {<data_key>: ..., "agent_log": [...]} and never raises.
    """
    from backend.agents.workers import (
        places_worker,
        food_worker,
        lodging_worker,
        flights_worker,
        events_worker,
    )
    from backend.agents.weather_agent import weather_agent_node

    workers = [
        places_worker, food_worker, lodging_worker,
        flights_worker, events_worker, weather_agent_node,
    ]

    results = await asyncio.gather(
        *(w(state) for w in workers), return_exceptions=True
    )

    merged: dict = {
        "places_data": [], "food_data": [], "lodging_data": [],
        "flights_data": {}, "events_data": [], "weather_data": [],
    }
    logs: list[str] = []
    for res in results:
        if isinstance(res, Exception):
            logger.warning("fallback_worker_error", error=str(res))
            continue
        for key in merged:
            if key in res:
                merged[key] = res[key]
        logs.extend(res.get("agent_log", []))

    merged["agent_log_delta"] = logs
    return merged


# ── The node ───────────────────────────────────────────────────────────────────

async def dynamic_intel_node(state: ItineraryState) -> ItineraryState:
    agent  = "DynamicIntel"
    params = build_params_from_state(state)
    logs   = [logline(agent, f"gathering live intel for {params.destination}")]

    # ── Primary: n8n gateway ──────────────────────────────────────────────────
    try:
        from backend.integrations.n8n_client import call_travel_intel
        payload = await call_travel_intel(params)
        mapped  = _map_payload(payload)
        logs.append(logline(
            agent,
            f"n8n gateway returned intel "
            f"({len(mapped['places_data'])} places, {len(mapped['food_data'])} food, "
            f"{len(mapped['lodging_data'])} hotels, {len(mapped['weather_data'])} weather days)",
        ))
        mapped["intel_source"] = "n8n"
        mapped["agent_log"] = logs
        return mapped
    except Exception as exc:
        logs.append(logline(
            agent,
            f"n8n unavailable ({type(exc).__name__}) — falling back to in-process tools",
        ))
        logger.info("n8n_fallback", reason=str(exc))

    # ── Fallback: in-process workers ──────────────────────────────────────────
    merged = await _run_workers_fallback(state)
    worker_logs = merged.pop("agent_log_delta", [])
    merged["intel_source"] = "in-process fallback"
    merged["agent_log"] = logs + worker_logs
    return merged

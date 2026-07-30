"""
backend/agents/workers.py
--------------------------
Parallel, tool-fetch worker nodes.

These run concurrently (LangGraph fan-out) after the orchestrator. Each worker
calls ONE real-data tool and writes ONLY its own state key plus an agent_log
delta — it never sets `status` (that would collide with sibling workers) and
never raises (so one slow/unkeyed API can't fail the whole plan).

Data written:
  places_worker  → places_data   (list[dict])
  food_worker    → food_data      (list[dict])
  lodging_worker → lodging_data   (list[dict])
  flights_worker → flights_data   (dict)
  events_worker  → events_data    (list[dict])
The weather worker is `weather_agent_node` (backend/agents/weather_agent.py).
"""

import dataclasses
import datetime

import structlog

from backend.agents.state import ItineraryState, logline, trip_duration

logger = structlog.get_logger(__name__)


def _asdicts(items) -> list[dict]:
    out = []
    for it in items or []:
        try:
            out.append(dataclasses.asdict(it))
        except Exception:
            if isinstance(it, dict):
                out.append(it)
    return out


async def places_worker(state: ItineraryState) -> ItineraryState:
    agent = "PlacesWorker"
    dest  = state.get("destination", "")
    prefs = state.get("preferences", {}) or {}
    try:
        from backend.tools import PlacesTool
        res = await PlacesTool().execute(
            city=dest, limit=14, interests=prefs.get("travel_style", []) or [],
        )
        places = _asdicts(res.data.places) if res.ok and res.data else []
        return {
            "places_data": places,
            "agent_log": [logline(agent, f"{len(places)} attractions via {res.source}")],
        }
    except Exception as exc:
        logger.warning("places_worker_error", error=str(exc))
        return {"places_data": [], "agent_log": [logline(agent, f"failed: {exc}")]}


async def food_worker(state: ItineraryState) -> ItineraryState:
    agent = "FoodWorker"
    dest  = state.get("destination", "")
    prefs = state.get("preferences", {}) or {}
    try:
        from backend.tools import RestaurantsTool
        res = await RestaurantsTool().execute(
            city=dest, limit=14, dietary=prefs.get("dietary_restrictions", []) or [],
        )
        food = _asdicts(res.data.restaurants) if res.ok and res.data else []
        return {
            "food_data": food,
            "agent_log": [logline(agent, f"{len(food)} restaurants via {res.source}")],
        }
    except Exception as exc:
        logger.warning("food_worker_error", error=str(exc))
        return {"food_data": [], "agent_log": [logline(agent, f"failed: {exc}")]}


async def lodging_worker(state: ItineraryState) -> ItineraryState:
    agent = "LodgingWorker"
    dest  = state.get("destination", "")
    prefs = state.get("preferences", {}) or {}
    start = state.get("start_date", "")
    end   = state.get("end_date", "")
    days  = trip_duration(state)
    budget = prefs.get("budget_usd", 1000)
    tier   = prefs.get("preferred_accommodation", "mid")
    max_night = int(max(30, (budget / max(days, 1)) * 0.5))
    try:
        from backend.tools import HotelsTool
        res = await HotelsTool().execute(
            city=dest, check_in=start, check_out=end,
            limit=8, max_price_usd=max_night, tier=tier,
        )
        hotels = _asdicts(res.data.hotels) if res.ok and res.data else []
        return {
            "lodging_data": hotels,
            "agent_log": [logline(agent, f"{len(hotels)} hotels ≤${max_night}/night via {res.source}")],
        }
    except Exception as exc:
        logger.warning("lodging_worker_error", error=str(exc))
        return {"lodging_data": [], "agent_log": [logline(agent, f"failed: {exc}")]}


async def flights_worker(state: ItineraryState) -> ItineraryState:
    agent    = "FlightsWorker"
    dest     = state.get("destination", "")
    entities = state.get("user_entities") or {}
    home     = entities.get("home_city")
    start    = state.get("start_date", "")
    end      = state.get("end_date", "")

    if not home:
        return {
            "flights_data": {},
            "agent_log": [logline(agent, "skipped — no home_city in profile")],
        }

    try:
        from backend.tools import FlightsTool
        res = await FlightsTool().execute(
            origin=home, destination=dest, depart_date=start, return_date=end,
        )
        data = dataclasses.asdict(res.data) if res.ok and res.data else {}
        n = len(data.get("offers", []) or [])
        cheapest = data.get("cheapest_price", 0) or 0
        return {
            "flights_data": data,
            "agent_log": [logline(agent, f"{n} offers {home}→{dest}, cheapest ${cheapest:.0f} via {res.source}")],
        }
    except Exception as exc:
        logger.warning("flights_worker_error", error=str(exc))
        return {"flights_data": {}, "agent_log": [logline(agent, f"failed: {exc}")]}


async def events_worker(state: ItineraryState) -> ItineraryState:
    agent = "EventsWorker"
    dest  = state.get("destination", "")
    start = state.get("start_date", "")
    end   = state.get("end_date", "")
    try:
        start_date = datetime.date.fromisoformat(start)
        end_date   = datetime.date.fromisoformat(end)

        from backend.tools import EventsTool
        res = await EventsTool().execute(
            city=dest, start_date=start_date, end_date=end_date, max_results=8,
        )
        events = _asdicts(res.data.events) if res.ok and res.data else []
        return {
            "events_data": events,
            "agent_log": [logline(agent, f"{len(events)} events via {res.source}")],
        }
    except Exception as exc:
        logger.warning("events_worker_error", error=str(exc))
        return {"events_data": [], "agent_log": [logline(agent, f"failed: {exc}")]}

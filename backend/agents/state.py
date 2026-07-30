"""
backend/agents/state.py
------------------------
Shared state schema for the LangGraph itinerary pipeline.

Every agent reads from and writes to this TypedDict.
LangGraph passes it through the graph as a single mutable object.

Flow of state:
  INITIAL (from API request)
    → GATHERING (PreferenceGatherer checks if enough info)
    → RETRIEVING (RetrieverAgent does RAG)
    → WEATHER (WeatherAgent fetches forecasts)
    → PLANNING (PlannerAgent builds draft)
    → OPTIMIZING (OptimizationAgent improves draft)
    → ENFORCING (ConstraintsEnforcer validates)
    → APPROVED or loops back to PLANNING with feedback
"""

import operator
from datetime import date
from typing import Annotated, Any, Literal, Optional
from typing_extensions import TypedDict


# ── Travel preferences (mirrored from itinerary router) ───────────────────────

class TravelPreferences(TypedDict, total=False):
    budget_usd: int
    pace: str                       # relaxed | moderate | packed
    travel_style: list[str]
    dietary_restrictions: list[str]
    accessibility_needs: list[str]
    companion_type: str             # solo | couple | family | group
    trip_duration_days: int
    preferred_accommodation: str    # budget | mid | luxury


# ── Activity / day structures ──────────────────────────────────────────────────

class ActivityItem(TypedDict, total=False):
    time: str
    title: str
    description: str
    location: str
    area: str
    category: str                   # attraction | food | transport | accommodation
    cost_usd: float
    duration_hours: float
    coordinates: Optional[dict]
    booking_required: bool
    dietary_notes: str


class ItineraryDay(TypedDict, total=False):
    day_number: int
    date: str
    theme: str
    weather_summary: str
    weather_emoji: str
    activities: list[ActivityItem]
    meals: list[ActivityItem]
    accommodation: Optional[dict]
    estimated_cost_usd: float
    distance_km: float              # total travel distance within day
    notes: str


# ── Main shared graph state ────────────────────────────────────────────────────

class ItineraryState(TypedDict, total=False):

    # ── Request info (set by API, never changed by agents) ────────────────────
    session_id: str
    itinerary_id: str
    destination: str
    start_date: str                 # ISO format: "2025-06-15"
    end_date: str
    num_travelers: int
    preferences: TravelPreferences

    # ── User profile from memory (loaded at graph entry) ──────────────────────
    user_entities: dict             # name, home_city, budget_usd, etc.

    # ── Agent outputs (accumulated through the graph) ─────────────────────────
    clarification_question: Optional[str]   # set by PreferenceGatherer if info missing
    rag_context: str                        # raw text from retriever (chat path)
    rag_chunks: list[dict]                   # structured chunks with metadata
    weather_data: list[dict]                # one dict per trip day (WeatherWorker)
    places_data: list[dict]                 # attractions (PlacesWorker)
    food_data: list[dict]                   # restaurants (FoodWorker)
    lodging_data: list[dict]                # hotels (LodgingWorker)
    flights_data: dict                      # flight offers (FlightsWorker / n8n)
    events_data: list[dict]                 # local events (EventsWorker / n8n)
    intel_md: str                           # scraped destination Markdown (n8n Branch C)
    intel_budget: dict                      # low/mid/high budget block (n8n budget node)
    intel_source: str                       # "n8n" or "in-process fallback"
    itinerary_draft: list[ItineraryDay]     # built by PlannerAgent
    optimized_draft: list[ItineraryDay]     # (legacy) kept for back-compat
    constraint_violations: list[str]        # found by Validator
    constraint_feedback: str                # fed back to PlannerAgent on loop
    final_itinerary: list[ItineraryDay]     # approved output

    # ── Cost summary ──────────────────────────────────────────────────────────
    total_estimated_cost_usd: float
    cost_breakdown: dict            # {accommodation, food, activities, transport}

    # ── Pipeline control ──────────────────────────────────────────────────────
    status: str                     # see Literal values below
    # agent_log uses an add-reducer so parallel worker nodes can append safely.
    # Every node must return ONLY its NEW lines (a delta), never the full list.
    agent_log: Annotated[list[str], operator.add]
    error: Optional[str]            # set on unrecoverable failure
    iteration_count: int            # loop guard (legacy; pipeline is now linear)


# Valid status values (string constants for compatibility)
STATUS_GATHERING   = "gathering"
STATUS_RETRIEVING  = "retrieving"
STATUS_WEATHER     = "weather"
STATUS_PLANNING    = "planning"
STATUS_OPTIMIZING  = "optimizing"
STATUS_ENFORCING   = "enforcing"
STATUS_APPROVED    = "approved"
STATUS_NEEDS_INFO  = "needs_clarification"
STATUS_FAILED      = "failed"


# ── Helper to build initial state from an API request ─────────────────────────

def build_initial_state(
    session_id: str,
    itinerary_id: str,
    destination: str,
    start_date: str,
    end_date: str,
    num_travelers: int,
    preferences: dict,
    user_entities: dict,
) -> ItineraryState:
    return ItineraryState(
        session_id=session_id,
        itinerary_id=itinerary_id,
        destination=destination,
        start_date=start_date,
        end_date=end_date,
        num_travelers=num_travelers,
        preferences=TravelPreferences(**{
            k: v for k, v in preferences.items()
            if k in TravelPreferences.__optional_keys__ | TravelPreferences.__required_keys__
        }),
        user_entities=user_entities,
        clarification_question=None,
        rag_context="",
        rag_chunks=[],
        weather_data=[],
        places_data=[],
        food_data=[],
        lodging_data=[],
        flights_data={},
        events_data=[],
        intel_md="",
        intel_budget={},
        intel_source="",
        itinerary_draft=[],
        optimized_draft=[],
        constraint_violations=[],
        constraint_feedback="",
        final_itinerary=[],
        total_estimated_cost_usd=0.0,
        cost_breakdown={},
        status=STATUS_GATHERING,
        agent_log=[],
        error=None,
        iteration_count=0,
    )


# ── Helpers ────────────────────────────────────────────────────────────────────

def logline(agent: str, message: str) -> str:
    """Format a single agent log line."""
    return f"[{agent}] {message}"


def log_agent(state: ItineraryState, agent: str, message: str) -> list[str]:
    """
    Return a single-entry log DELTA: ``[ "[Agent] message" ]``.

    ``agent_log`` uses an add-reducer, so every node must return ONLY its new
    lines. Nodes that emit several lines accumulate them in a local list, e.g.
    ``logs = [logline(agent, "a")]; logs.append(logline(agent, "b"))`` and then
    ``return {"agent_log": logs, ...}``. The ``state`` arg is accepted for
    backward compatibility but intentionally ignored.
    """
    return [logline(agent, message)]


def trip_duration(state: ItineraryState) -> int:
    """Return number of trip days from start/end date strings."""
    from datetime import date
    try:
        start = date.fromisoformat(state["start_date"])
        end   = date.fromisoformat(state["end_date"])
        return max(1, (end - start).days)
    except Exception:
        return 5  # safe default

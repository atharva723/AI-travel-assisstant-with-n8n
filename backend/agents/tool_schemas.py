"""
backend/agents/tool_schemas.py
-------------------------------
Contract for the `get_dynamic_travel_intel` tool exposed by the n8n gateway.

The itinerary pipeline invokes this DETERMINISTICALLY (it already has every
parameter from the request form + memory), but the JSON function-calling schema is
defined here so the same tool can later be bound to an LLM (OpenAI / LangChain
`bind_tools`) for agentic use without changing the contract.

Two things live here:
  1. `TravelIntelParams` — a Pydantic model used to build/validate the request body.
  2. `GET_DYNAMIC_TRAVEL_INTEL_SCHEMA` — the OpenAI/LangChain-compatible JSON schema.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


# ── Request parameter models ───────────────────────────────────────────────────

class TravelDates(BaseModel):
    start: str = Field(..., description="Trip start date, ISO 'YYYY-MM-DD'")
    end: str = Field(..., description="Trip end date, ISO 'YYYY-MM-DD'")


class TravelIntelParams(BaseModel):
    """Validated payload sent to the n8n webhook (and the tool-call arguments)."""

    destination: str = Field(..., min_length=1, description="Destination city, e.g. 'Tokyo'")
    origin: Optional[str] = Field(default=None, description="Origin city for flights, e.g. 'Mumbai'")
    travel_dates: TravelDates = Field(..., description="Trip start/end dates")
    budget_currency: str = Field(default="USD", description="ISO currency code for budgeting, e.g. 'USD'")
    interests: list[str] = Field(default_factory=list, description="Traveller interests, e.g. ['food','culture']")


# ── Function-calling schema (OpenAI / LangChain tool format) ───────────────────

GET_DYNAMIC_TRAVEL_INTEL_SCHEMA: dict = {
    "type": "function",
    "function": {
        "name": "get_dynamic_travel_intel",
        "description": (
            "Fetch real-time, consolidated travel intelligence for a destination — "
            "attractions, restaurants, hotels, flights, local events, weather and FX — "
            "via the n8n orchestration gateway. Use for any city and any trip dates "
            "instead of static knowledge."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "destination": {
                    "type": "string",
                    "description": "Destination city, e.g. 'Tokyo'.",
                },
                "origin": {
                    "type": "string",
                    "description": "Origin city for flight pricing, e.g. 'Mumbai'. Optional.",
                },
                "travel_dates": {
                    "type": "object",
                    "properties": {
                        "start": {"type": "string", "description": "ISO date YYYY-MM-DD"},
                        "end": {"type": "string", "description": "ISO date YYYY-MM-DD"},
                    },
                    "required": ["start", "end"],
                    "description": "Trip start and end dates.",
                },
                "budget_currency": {
                    "type": "string",
                    "description": "ISO currency code for budgeting, e.g. 'USD', 'INR'.",
                    "default": "USD",
                },
                "interests": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Traveller interests, e.g. ['food','culture','nature'].",
                },
            },
            "required": ["destination", "travel_dates"],
        },
    },
}


def build_params_from_state(state: dict) -> TravelIntelParams:
    """Construct `TravelIntelParams` from an ItineraryState dict."""
    prefs = state.get("preferences", {}) or {}
    entities = state.get("user_entities", {}) or {}
    return TravelIntelParams(
        destination=state.get("destination", ""),
        origin=entities.get("home_city"),
        travel_dates=TravelDates(
            start=state.get("start_date", ""),
            end=state.get("end_date", ""),
        ),
        budget_currency=prefs.get("budget_currency", "USD"),
        interests=list(prefs.get("travel_style", []) or []),
    )


# ── Per-flow schemas (for LLM tool-routing in chat) ────────────────────────────
# Each modular n8n flow is exposed as its own tool so llama3.2 can pick the right
# one(s) for a chat question (few, distinct tools = the reliable regime). All share
# the same TravelIntelParams body.

def _flow_schema(name: str, description: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": GET_DYNAMIC_TRAVEL_INTEL_SCHEMA["function"]["parameters"],
        },
    }


FLOW_TOOL_SCHEMAS: dict = {
    "get_places":   _flow_schema("get_places",   "Top attractions/sights for a destination (OpenTripMap)."),
    "get_food":     _flow_schema("get_food",     "Restaurants and food spots for a destination (Geoapify)."),
    "get_stays":    _flow_schema("get_stays",    "Hotels/lodging with nightly prices (Hotellook)."),
    "get_flights":  _flow_schema("get_flights",  "Flight prices from origin to destination (Aviasales)."),
    "get_logistics":_flow_schema("get_logistics","Weather forecast, local events and FX for a destination."),
    "scrape_intel": _flow_schema("scrape_intel", "Fresh scraped local tips/reviews/hidden-gems as Markdown (Apify)."),
}

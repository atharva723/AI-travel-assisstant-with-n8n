"""
backend/agents/preference_gatherer.py
---------------------------------------
PreferenceGatherer agent.

Responsibility:
  Check whether the state has enough information to build an itinerary.
  If not → set clarification_question and status=needs_clarification.
  If yes → merge user_entities into preferences and proceed.

Required fields to proceed:
  - destination (always present from API request)
  - start_date + end_date
  - budget_usd (from preferences OR user_entities)

Optional but used if present:
  - dietary_restrictions (from preferences OR user_entities)
  - travel_style, pace, companion_type
"""

from backend.agents.state import (
    ItineraryState,
    STATUS_NEEDS_INFO,
    STATUS_RETRIEVING,
    logline,
    trip_duration,
)


def preference_gatherer_node(state: ItineraryState) -> ItineraryState:
    """
    LangGraph node — runs synchronously.
    Returns a partial state dict with only the fields this agent changes.
    """
    agent = "PreferenceGatherer"
    logs  = [logline(agent, "checking preferences")]

    prefs      = dict(state.get("preferences") or {})
    entities   = dict(state.get("user_entities") or {})
    destination = state.get("destination", "").strip()

    # ── Merge user_entities into preferences (entities take precedence) ───────
    # Budget
    if not prefs.get("budget_usd") and entities.get("budget_usd"):
        prefs["budget_usd"] = entities["budget_usd"]

    # Dietary
    if not prefs.get("dietary_restrictions") and entities.get("dietary_restrictions"):
        prefs["dietary_restrictions"] = entities["dietary_restrictions"]

    # Pace
    if not prefs.get("pace") and entities.get("pace"):
        prefs["pace"] = entities["pace"]

    # Travel style
    if not prefs.get("travel_style") and entities.get("travel_style"):
        prefs["travel_style"] = entities["travel_style"]

    # Companion type
    if not prefs.get("companion_type") and entities.get("companion_type"):
        prefs["companion_type"] = entities["companion_type"]

    # Preferred accommodation
    if not prefs.get("preferred_accommodation") and entities.get("preferred_accommodation"):
        prefs["preferred_accommodation"] = entities["preferred_accommodation"]

    # ── Validate required fields ──────────────────────────────────────────────
    missing = []

    if not destination:
        missing.append("destination city")

    start = state.get("start_date", "")
    end   = state.get("end_date", "")
    if not start or not end:
        missing.append("travel dates (start and end)")
    else:
        days = trip_duration(state)
        if days < 1:
            missing.append("valid date range (end must be after start)")

    if not prefs.get("budget_usd"):
        missing.append("total budget in USD")

    if missing:
        question = (
            f"To plan your {destination or 'trip'}, I need a few more details:\n"
            + "\n".join(f"• {m}" for m in missing)
            + "\n\nCould you provide these?"
        )
        logs.append(logline(agent, f"missing: {missing}"))
        return {
            "preferences": prefs,
            "status": STATUS_NEEDS_INFO,
            "clarification_question": question,
            "agent_log": logs,
        }

    # ── Set defaults for optional fields ──────────────────────────────────────
    if not prefs.get("pace"):
        prefs["pace"] = "moderate"
    if not prefs.get("travel_style"):
        prefs["travel_style"] = ["culture", "food"]
    if not prefs.get("dietary_restrictions"):
        prefs["dietary_restrictions"] = []
    if not prefs.get("companion_type"):
        prefs["companion_type"] = "solo"
    if not prefs.get("preferred_accommodation"):
        # Auto-select based on budget per day
        budget = prefs["budget_usd"]
        days   = trip_duration(state)
        daily  = budget / max(days, 1)
        if daily < 80:
            prefs["preferred_accommodation"] = "budget"
        elif daily < 250:
            prefs["preferred_accommodation"] = "mid"
        else:
            prefs["preferred_accommodation"] = "luxury"

    logs.append(logline(
        agent,
        (
            f"ready — destination={destination}, days={trip_duration(state)}, "
            f"budget=${prefs['budget_usd']:,}, pace={prefs['pace']}, "
            f"dietary={prefs.get('dietary_restrictions', [])}"
        ),
    ))

    return {
        "preferences": prefs,
        "status": STATUS_RETRIEVING,
        "clarification_question": None,
        "agent_log": logs,
    }
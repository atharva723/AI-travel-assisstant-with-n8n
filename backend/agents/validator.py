"""
backend/agents/validator.py
----------------------------
Final validation gate (no loop).

Replaces the old ConstraintsEnforcer→Planner self-correction loop and the
separate OptimizationAgent. It runs once:

  1. Checks budget / pace / dietary and records any violations (informational —
     surfaced to the UI, never triggers a replan).
  2. Computes the cost breakdown {accommodation, food, activities} from the
     day objects so the UI cost bar has real numbers.
  3. Always approves — the itinerary the planner produced is the final one.
"""

import structlog

from backend.agents.state import (
    ItineraryState,
    STATUS_APPROVED,
    logline,
    trip_duration,
)

logger = structlog.get_logger(__name__)

BUDGET_TOLERANCE = 0.15   # allow 15% over budget before flagging
PACE_TARGETS     = {"relaxed": (1, 3), "moderate": (3, 6), "packed": (5, 10)}

_DIETARY_KEYWORDS = {
    "vegetarian": {"vegetarian", "veggie", "plant", "meatless", "veg"},
    "vegan":      {"vegan", "plant-based", "dairy-free", "egg-free"},
    "halal":      {"halal", "muslim-friendly"},
    "kosher":     {"kosher"},
    "gluten-free":{"gluten-free", "gluten free", "gf"},
}


def _cost_breakdown(draft: list) -> dict:
    """Sum per-category costs across all days for the UI cost bar."""
    accommodation = food = activities = 0.0
    for day in draft:
        accom = day.get("accommodation") or {}
        accommodation += float(accom.get("cost_per_night_usd", 0) or 0)
        for meal in day.get("meals", []):
            food += float(meal.get("cost_usd", 0) or 0)
        for act in day.get("activities", []):
            activities += float(act.get("cost_usd", 0) or 0)
    return {
        "accommodation": round(accommodation, 2),
        "food":          round(food, 2),
        "activities":    round(activities, 2),
    }


async def validator_node(state: ItineraryState) -> ItineraryState:
    """LangGraph node — validate once, compute costs, always approve."""
    agent = "Validator"
    logs  = [logline(agent, "validating itinerary")]

    draft      = state.get("itinerary_draft", []) or []
    prefs      = state.get("preferences", {})
    budget     = prefs.get("budget_usd", float("inf"))
    pace       = prefs.get("pace", "moderate")
    dietary    = [d.lower() for d in prefs.get("dietary_restrictions", [])]
    total_cost = state.get("total_estimated_cost_usd", 0)

    violations: list[str] = []

    # ── Budget ────────────────────────────────────────────────────────────────
    if total_cost > budget * (1 + BUDGET_TOLERANCE):
        overage = total_cost - budget
        violations.append(
            f"Budget: estimated ${total_cost:.0f} vs budget ${budget:,.0f} "
            f"(${overage:.0f} over)."
        )

    # ── Pace ──────────────────────────────────────────────────────────────────
    min_acts, max_acts = PACE_TARGETS.get(pace, (3, 6))
    for day in draft:
        n = len(day.get("activities", []))
        if n < min_acts:
            violations.append(
                f"Pace: Day {day.get('day_number', '?')} has {n} activities "
                f"(‘{pace}’ suggests at least {min_acts})."
            )
        elif n > max_acts:
            violations.append(
                f"Pace: Day {day.get('day_number', '?')} has {n} activities "
                f"(‘{pace}’ suggests at most {max_acts})."
            )

    # ── Dietary ───────────────────────────────────────────────────────────────
    for restriction in dietary:
        keywords = _DIETARY_KEYWORDS.get(restriction, {restriction})
        for day in draft:
            for meal in day.get("meals", []):
                text = (
                    meal.get("title", "") + " " + meal.get("description", "") +
                    " " + meal.get("dietary_notes", "")
                ).lower()
                if not any(kw in text for kw in keywords):
                    violations.append(
                        f"Dietary: Day {day.get('day_number', '?')} "
                        f"‘{meal.get('title', 'meal')}’ does not confirm {restriction} options."
                    )

    # ── Missing days ──────────────────────────────────────────────────────────
    expected_days = trip_duration(state)
    if len(draft) < expected_days:
        violations.append(
            f"Coverage: itinerary has {len(draft)} of {expected_days} expected days."
        )

    breakdown = _cost_breakdown(draft)

    logs.append(logline(
        agent,
        f"approved — {len(draft)} days, ~${total_cost:.0f} ({len(violations)} note(s))",
    ))

    return {
        "constraint_violations": violations,
        "cost_breakdown":        breakdown,
        "final_itinerary":       draft,
        "status":                STATUS_APPROVED,
        "agent_log":             logs,
    }

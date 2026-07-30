"""Itinerary pipeline — initial state, cost breakdown, and validator output.

These cover the day-object shape the frontend renders without needing Ollama.
"""

from backend.agents.state import build_initial_state
from backend.agents.validator import _cost_breakdown, validator_node


def _sample_days():
    return [
        {
            "day_number": 1,
            "date": "2025-06-15",
            "theme": "Arrival",
            "estimated_cost_usd": 200,
            "accommodation": {"name": "Hotel A", "area": "Center", "cost_per_night_usd": 100},
            "activities": [
                {"time": "10:00", "title": "Museum", "category": "attraction", "cost_usd": 20},
                {"time": "14:00", "title": "Park", "category": "attraction", "cost_usd": 0},
                {"time": "16:00", "title": "Market", "category": "attraction", "cost_usd": 10},
            ],
            "meals": [
                {"time": "08:00", "title": "Breakfast", "category": "food", "cost_usd": 10},
                {"time": "19:00", "title": "Dinner", "category": "food", "cost_usd": 30},
            ],
        }
    ]


def test_build_initial_state_has_required_keys():
    state = build_initial_state(
        session_id="s", itinerary_id="i", destination="Tokyo",
        start_date="2025-06-15", end_date="2025-06-20", num_travelers=2,
        preferences={"budget_usd": 2000, "pace": "moderate"}, user_entities={},
    )
    for key in ("destination", "start_date", "end_date", "preferences", "status", "agent_log"):
        assert key in state


def test_cost_breakdown_sums_by_category():
    bd = _cost_breakdown(_sample_days())
    assert bd["accommodation"] == 100
    assert bd["food"] == 40
    assert bd["activities"] == 30


async def test_validator_approves_and_shapes_output():
    state = {
        "itinerary_draft": _sample_days(),
        "preferences": {"budget_usd": 2000, "pace": "moderate", "dietary_restrictions": []},
        "total_estimated_cost_usd": 200,
        "start_date": "2025-06-15",
        "end_date": "2025-06-16",
        "agent_log": [],
    }
    out = await validator_node(state)
    assert out["status"] == "approved"
    assert out["final_itinerary"] == state["itinerary_draft"]
    assert set(out["cost_breakdown"]) == {"accommodation", "food", "activities"}
    assert isinstance(out["constraint_violations"], list)

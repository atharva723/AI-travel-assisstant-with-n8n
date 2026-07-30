"""
dynamic_intel node — n8n mapping path and in-process fallback path.

No network: the n8n client and the fallback workers are monkeypatched.
"""

import backend.integrations.n8n_client as n8n_client
import backend.agents.workers as W
import backend.agents.weather_agent as wa
from backend.agents.intel import _map_payload, dynamic_intel_node
from backend.agents.tool_schemas import TravelDates, TravelIntelParams
from backend.integrations.n8n_mock import mock_intel_payload


def _state():
    return {
        "destination": "Tokyo",
        "start_date": "2026-04-10",
        "end_date": "2026-04-13",
        "num_travelers": 1,
        "preferences": {"budget_usd": 2000, "travel_style": ["food"]},
        "user_entities": {"home_city": "Mumbai"},
        "agent_log": [],
    }


# ── Pure mapping ──────────────────────────────────────────────────────────────

def test_map_payload_fills_all_state_keys():
    params = TravelIntelParams(
        destination="Tokyo", origin="Mumbai",
        travel_dates=TravelDates(start="2026-04-10", end="2026-04-13"),
    )
    mapped = _map_payload(mock_intel_payload(params))
    assert mapped["places_data"] and mapped["food_data"] and mapped["lodging_data"]
    assert mapped["weather_data"] and isinstance(mapped["flights_data"], dict)
    assert isinstance(mapped["intel_budget"], dict) and mapped["intel_md"]


# ── n8n success path ──────────────────────────────────────────────────────────

async def test_intel_node_uses_n8n_when_available(monkeypatch):
    async def _fake_call(params, **kw):
        return mock_intel_payload(params)

    monkeypatch.setattr(n8n_client, "call_travel_intel", _fake_call)

    out = await dynamic_intel_node(_state())
    assert out["intel_source"] == "n8n"
    assert len(out["places_data"]) >= 1
    assert len(out["weather_data"]) == 3           # 3-day trip
    assert "status" not in out                       # never sets status
    assert any("n8n gateway returned" in line for line in out["agent_log"])


# ── Fallback path ─────────────────────────────────────────────────────────────

async def test_intel_node_falls_back_to_workers(monkeypatch):
    async def _boom(params, **kw):
        raise n8n_client.N8nUnavailableError("down")

    monkeypatch.setattr(n8n_client, "call_travel_intel", _boom)

    # Stub the in-process workers so the fallback does no network I/O.
    async def _places(s):  return {"places_data": [{"name": "P"}], "agent_log": ["[PlacesWorker] ok"]}
    async def _food(s):    return {"food_data": [{"name": "F"}], "agent_log": ["[FoodWorker] ok"]}
    async def _lodge(s):   return {"lodging_data": [{"name": "H"}], "agent_log": ["[LodgingWorker] ok"]}
    async def _flights(s): return {"flights_data": {"cheapest_price": 400}, "agent_log": ["[FlightsWorker] ok"]}
    async def _events(s):  return {"events_data": [{"name": "E"}], "agent_log": ["[EventsWorker] ok"]}
    async def _weather(s): return {"weather_data": [{"day_number": 1}], "agent_log": ["[WeatherAgent] ok"]}

    monkeypatch.setattr(W, "places_worker", _places)
    monkeypatch.setattr(W, "food_worker", _food)
    monkeypatch.setattr(W, "lodging_worker", _lodge)
    monkeypatch.setattr(W, "flights_worker", _flights)
    monkeypatch.setattr(W, "events_worker", _events)
    monkeypatch.setattr(wa, "weather_agent_node", _weather)

    out = await dynamic_intel_node(_state())
    assert out["intel_source"] == "in-process fallback"
    assert out["places_data"] == [{"name": "P"}]
    assert out["flights_data"] == {"cheapest_price": 400}
    joined = " ".join(out["agent_log"])
    assert "falling back" in joined and "PlacesWorker" in joined

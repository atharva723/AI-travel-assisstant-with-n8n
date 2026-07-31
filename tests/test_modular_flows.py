"""
Modular n8n flows — call_flow client + dynamic_intel across 6 flows.

No network: the n8n client's `call_flow` and the in-process fallbacks are
monkeypatched. Verifies (a) per-flow fallback when a flow is unavailable, and
(b) mapping when the n8n flows succeed.
"""

import types

import backend.integrations.n8n_client as n8n_client
import backend.agents.intel as intel
from backend.agents.intel import dynamic_intel_node
from backend.agents.tool_schemas import TravelDates, TravelIntelParams, FLOW_TOOL_SCHEMAS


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


# ── call_flow client ──────────────────────────────────────────────────────────

async def test_call_flow_disabled_raises(monkeypatch):
    fake = types.SimpleNamespace(n8n_enabled=False, n8n_base_url="", n8n_timeout_s=5, n8n_max_retries=2)
    monkeypatch.setattr(n8n_client, "get_settings", lambda: fake)
    import pytest
    with pytest.raises(n8n_client.N8nDisabledError):
        await n8n_client.call_flow("get_places", {"destination": "Tokyo"})


async def test_call_flow_builds_url_and_returns(monkeypatch):
    captured = {}
    fake = types.SimpleNamespace(
        n8n_enabled=True, n8n_base_url="http://localhost:5678/webhook",
        n8n_timeout_s=5, n8n_max_retries=2,
    )
    monkeypatch.setattr(n8n_client, "get_settings", lambda: fake)

    class _Resp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"places": [{"name": "Senso-ji"}]}

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None):
            captured["url"] = url
            captured["body"] = json
            return _Resp()

    monkeypatch.setattr(n8n_client.httpx, "AsyncClient", _Client)
    out = await n8n_client.call_flow("get_places", {"destination": "Tokyo"})
    assert out == {"places": [{"name": "Senso-ji"}]}
    assert captured["url"] == "http://localhost:5678/webhook/get_places"


# ── dynamic_intel: full fallback (no n8n) ─────────────────────────────────────

async def test_intel_all_fallback_when_flows_disabled(monkeypatch):
    async def _disabled(flow, body, **kw):
        raise n8n_client.N8nDisabledError("off")
    monkeypatch.setattr(n8n_client, "call_flow", _disabled)

    # Stub the in-process fallbacks so there is no network I/O.
    import backend.agents.workers as W
    import backend.agents.weather_agent as wa
    async def _places(s):  return {"places_data": [{"name": "P"}]}
    async def _food(s):    return {"food_data": [{"name": "F"}]}
    async def _lodge(s):   return {"lodging_data": [{"name": "H"}]}
    async def _flights(s): return {"flights_data": {"cheapest_price": 400}}
    async def _events(s):  return {"events_data": [{"name": "E"}]}
    async def _weather(s): return {"weather_data": [{"day_number": 1}]}
    monkeypatch.setattr(W, "places_worker", _places)
    monkeypatch.setattr(W, "food_worker", _food)
    monkeypatch.setattr(W, "lodging_worker", _lodge)
    monkeypatch.setattr(W, "flights_worker", _flights)
    monkeypatch.setattr(W, "events_worker", _events)
    monkeypatch.setattr(wa, "weather_agent_node", _weather)

    out = await dynamic_intel_node(_state())
    assert out["intel_source"] == "in-process fallback"
    assert out["places_data"] == [{"name": "P"}]
    assert out["food_data"] == [{"name": "F"}]
    assert out["lodging_data"] == [{"name": "H"}]
    assert out["flights_data"] == {"cheapest_price": 400}
    assert out["weather_data"] == [{"day_number": 1}]
    assert out["events_data"] == [{"name": "E"}]
    assert "status" not in out                    # never sets status
    assert any("6 modular flows" in l for l in out["agent_log"])


# ── dynamic_intel: n8n flows succeed ──────────────────────────────────────────

async def test_intel_maps_n8n_flow_payloads(monkeypatch):
    async def _flow(flow, body, **kw):
        return {
            "get_places":   {"places": [{"name": "Senso-ji"}]},
            "get_food":     {"restaurants": [{"name": "Ichiran"}]},
            "get_stays":    {"hotels": [{"name": "Hotel A"}]},
            "get_flights":  {"flights": {"cheapest_price": 480, "offers": [{"airline": "AI"}]}},
            "get_logistics":{"weather": [{"day_number": 1}, {"day_number": 2}], "events": [{"name": "Fest", "date": "2026-04-10"}]},
            "scrape_intel": {"intel_md": "## Local tips\n- eat ramen", "events": []},
        }[flow]
    monkeypatch.setattr(n8n_client, "call_flow", _flow)

    out = await dynamic_intel_node(_state())
    assert out["intel_source"] == "n8n"
    assert out["places_data"][0]["name"] == "Senso-ji"
    assert out["food_data"][0]["name"] == "Ichiran"
    assert out["lodging_data"][0]["name"] == "Hotel A"
    assert out["flights_data"]["cheapest_price"] == 480
    assert len(out["weather_data"]) == 2
    assert out["events_data"][0]["name"] == "Fest"
    assert "ramen" in out["intel_md"]


# ── per-flow independence: one flow down, others via n8n ──────────────────────

async def test_intel_mixed_one_flow_falls_back(monkeypatch):
    async def _flow(flow, body, **kw):
        if flow == "get_food":
            raise n8n_client.N8nUnavailableError("food flow down")
        return {
            "get_places":   {"places": [{"name": "Senso-ji"}]},
            "get_stays":    {"hotels": []},
            "get_flights":  {"flights": {}},
            "get_logistics":{"weather": [], "events": []},
            "scrape_intel": {"intel_md": ""},
        }.get(flow, {})
    monkeypatch.setattr(n8n_client, "call_flow", _flow)

    import backend.agents.workers as W
    async def _food(s): return {"food_data": [{"name": "FallbackFood"}]}
    monkeypatch.setattr(W, "food_worker", _food)

    out = await dynamic_intel_node(_state())
    # places came from n8n, food from the in-process fallback
    assert out["places_data"][0]["name"] == "Senso-ji"
    assert out["food_data"][0]["name"] == "FallbackFood"
    assert out["intel_source"] == "n8n"           # at least one flow used n8n


# ── schema sanity ─────────────────────────────────────────────────────────────

def test_flow_tool_schemas_present():
    assert set(FLOW_TOOL_SCHEMAS) == {
        "get_places", "get_food", "get_stays", "get_flights", "get_logistics", "scrape_intel"
    }
    for s in FLOW_TOOL_SCHEMAS.values():
        assert s["function"]["name"] and s["function"]["parameters"]["required"]

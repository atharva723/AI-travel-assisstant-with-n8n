"""
Parallel itinerary pipeline — orchestrator, workers, planner helpers, and a full
fan-out graph run (mocked tools + stubbed weather/LLM) proving the concurrent
workers merge into shared state without a reducer collision.
"""

import backend.tools as tools_pkg
from backend.agents import workers as W
from backend.agents.orchestrator import orchestrator_node
from backend.agents.planner_agent import (
    _apply_events,
    _apply_flights,
    _hotel_from_lodging,
    _live_context,
)
from backend.tools.events_tool import Event, EventsResult
from backend.tools.flights_tool import FlightOffer, FlightsResult
from backend.tools.hotels_tool import Hotel, HotelsResult
from backend.tools.places_tool import Attraction, PlacesResult
from backend.tools.restaurants_tool import Restaurant, RestaurantsResult


# ── Orchestrator ──────────────────────────────────────────────────────────────

def test_orchestrator_includes_flights_when_home_city_known():
    out = orchestrator_node({"destination": "Tokyo", "user_entities": {"home_city": "Mumbai"}})
    assert out["status"]
    joined = " ".join(out["agent_log"])
    assert "flights" in joined and "Mumbai" in joined


def test_orchestrator_omits_flights_without_home_city():
    out = orchestrator_node({"destination": "Tokyo", "user_entities": {}})
    assert "flights" not in " ".join(out["agent_log"])


# ── Planner helpers (pure, no LLM) ────────────────────────────────────────────

def test_live_context_uses_real_names():
    ctx = _live_context(
        [{"name": "Senso-ji", "category": "temple", "area": "Asakusa"}],
        [{"name": "Ichiran", "cuisine": "ramen", "area": "Shibuya", "dietary_tags": ["halal"]}],
    )
    assert "Senso-ji" in ctx and "Ichiran" in ctx and "halal" in ctx


def test_hotel_from_lodging_picks_cheapest_first():
    h = _hotel_from_lodging(
        [{"name": "A", "area": "X", "price_per_night_usd": 80},
         {"name": "B", "price_per_night_usd": 200}],
        {"preferred_accommodation": "mid"},
    )
    assert h["name"] == "A" and h["cost_per_night_usd"] == 80


def test_apply_flights_adds_note_and_cost():
    itin = [{"estimated_cost_usd": 100, "notes": ""}]
    added = _apply_flights(itin, {"origin": "Mumbai", "cheapest_price": 450, "offers": [{"airline": "AI"}]})
    assert added == 450
    assert "Flight from Mumbai" in itin[0]["notes"]
    assert itin[0]["estimated_cost_usd"] == 550


def test_apply_flights_noop_when_no_offers():
    assert _apply_flights([{"estimated_cost_usd": 100}], {}) == 0.0


def test_apply_events_adds_matching_day_activity():
    itin = [
        {"date": "2025-06-15", "activities": [], "estimated_cost_usd": 100},
        {"date": "2025-06-16", "activities": [], "estimated_cost_usd": 100},
    ]
    event = {
        "name": "Tokyo Jazz Night",
        "date": "2025-06-16",
        "time": "20:30",
        "venue": "Blue Note Tokyo",
        "city": "Tokyo",
        "category": "music",
        "genre": "Jazz",
        "price_min_usd": 40.0,
    }

    assert _apply_events(itin, [event]) == 1
    assert itin[0]["activities"] == []
    assert len(itin[1]["activities"]) == 1
    assert itin[1]["activities"][0]["category"] == "event"


# ── Fake tools (return the real result dataclasses) ───────────────────────────

class _Res:
    def __init__(self, data, source="fake"):
        self.ok, self.data, self.source = True, data, source


class _FakePlaces:
    async def execute(self, **kw):
        a = Attraction("Senso-ji", "temple", "Asakusa", 0.0, 0.0, "", 0.0, 1.5, "x1")
        return _Res(PlacesResult("Tokyo", 1, [a], "now"))


class _FakeFood:
    async def execute(self, **kw):
        r = Restaurant("Ichiran", "ramen", "Shibuya", 0.0, 0.0, 2, 25.0, 4.5, [], "f1")
        return _Res(RestaurantsResult("Tokyo", 1, [r], "now"))


class _FakeHotels:
    async def execute(self, **kw):
        h = Hotel("Tokyo Mid Hotel", "Shinjuku", 120.0, 4.0, 8.5, 0.0, 0.0, "h1")
        return _Res(HotelsResult("Tokyo", "2025-06-15", "2025-06-17", 1, [h], "now"))


class _FakeFlights:
    async def execute(self, **kw):
        o = FlightOffer(450.0, "AI", "2025-06-15", "2025-06-17", 0, "AI101", "http://x")
        return _Res(FlightsResult("Mumbai", "Tokyo", "BOM", "TYO", "usd", 450.0, [o], "", "now"))


class _FakeEvents:
    async def execute(self, **kw):
        e = Event(
            "ev1", "Tokyo Jazz Night", "2025-06-16", "20:30", "Blue Note Tokyo",
            "Minato City, Tokyo", "Tokyo", "music", "Jazz", 40.0, 80.0,
            "$40–$80", "http://event", "", "onsale", None,
        )
        return _Res(EventsResult("Tokyo", "2025-06-15", "2025-06-17", 1, [e], "now"))


# ── Workers ───────────────────────────────────────────────────────────────────

async def test_places_worker_shape(monkeypatch):
    monkeypatch.setattr(tools_pkg, "PlacesTool", _FakePlaces)
    out = await W.places_worker({"destination": "Tokyo", "preferences": {}})
    assert "status" not in out                      # workers never set status
    assert out["places_data"][0]["name"] == "Senso-ji"
    assert isinstance(out["agent_log"], list)


async def test_flights_worker_skips_without_home_city():
    out = await W.flights_worker({"destination": "Tokyo", "user_entities": {}})
    assert out["flights_data"] == {}
    assert "skipped" in out["agent_log"][0]


# ── Full parallel graph — proves concurrent merge with no collision ───────────

async def test_parallel_graph_merges_without_collision(monkeypatch):
    # Hermetic: force n8n off so dynamic_intel uses the in-process fake tools,
    # regardless of the developer's .env (which may enable a live n8n).
    import backend.integrations.n8n_client as _n8n
    async def _disabled(flow, body, **kw):
        raise _n8n.N8nDisabledError("disabled in test")
    monkeypatch.setattr(_n8n, "call_flow", _disabled)

    monkeypatch.setattr(tools_pkg, "PlacesTool", _FakePlaces)
    monkeypatch.setattr(tools_pkg, "RestaurantsTool", _FakeFood)
    monkeypatch.setattr(tools_pkg, "HotelsTool", _FakeHotels)
    monkeypatch.setattr(tools_pkg, "FlightsTool", _FakeFlights)
    monkeypatch.setattr(tools_pkg, "EventsTool", _FakeEvents)

    # Stub the weather worker (avoid network) — patch before building the graph.
    import backend.agents.weather_agent as wa
    async def _fake_weather(state):
        return {"weather_data": [], "agent_log": ["[WeatherAgent] stub"]}
    monkeypatch.setattr(wa, "weather_agent_node", _fake_weather)

    # Stub the per-day LLM generation (avoid Ollama).
    import backend.agents.planner_agent as pa
    async def _fake_day(**kw):
        return {
            "day_number": kw["day_number"], "date": kw["day_date"], "theme": "t",
            "activities": [], "meals": [], "estimated_cost_usd": 100,
        }
    monkeypatch.setattr(pa, "_generate_one_day", _fake_day)

    from backend.agents.state import build_initial_state
    from backend.agents.supervisor import build_itinerary_graph

    graph = build_itinerary_graph()
    state = build_initial_state(
        session_id="s", itinerary_id="i", destination="Tokyo",
        start_date="2025-06-15", end_date="2025-06-17", num_travelers=1,
        preferences={"budget_usd": 2000, "pace": "moderate"},
        user_entities={"home_city": "Mumbai"},
    )

    final = await graph.ainvoke(state)

    assert final["status"] == "approved"
    assert len(final["final_itinerary"]) == 2
    # dynamic_intel ran (n8n disabled in tests → in-process fallback per domain):
    joined = " ".join(final["agent_log"])
    assert "DynamicIntel" in joined and "modular flows" in joined
    assert final["intel_source"] == "in-process fallback"
    # Real hotel + flight were woven in (via the fallback tools):
    assert final["final_itinerary"][0]["accommodation"]["name"] == "Tokyo Mid Hotel"
    assert "Flight from Mumbai" in final["final_itinerary"][0].get("notes", "")
    event_activities = [
        a for a in final["final_itinerary"][1]["activities"]
        if a.get("category") == "event"
    ]
    assert event_activities and event_activities[0]["title"] == "Tokyo Jazz Night"

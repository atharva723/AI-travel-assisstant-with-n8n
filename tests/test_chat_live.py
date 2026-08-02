"""
Chat live-data router + flights cache.

No network: n8n `call_flow` and the in-process fallback workers are monkeypatched.
Verifies (a) flights results are cached to protect the Aviationstack quota,
(b) deterministic destination/intent detection, and (c) fallback flags that drive
the chat "our services are down" disclaimer.
"""

import backend.integrations.n8n_client as n8n_client
import backend.agents.intel as intel
from backend.rag.live_router import detect_route, gather_live, _detect_intents


# ── Flights cache (quota protection) ──────────────────────────────────────────

async def test_flights_result_is_cached(monkeypatch):
    from backend.cache.ttl_cache import get_cache
    cache = await get_cache()
    await cache.invalidate_prefix("intel:")

    calls = {"n": 0}

    async def _flow(flow, body, **kw):
        calls["n"] += 1
        return {"flights": {"cheapest_price": 700, "offers": [{"airline": "JAL", "price": 700}]}}

    monkeypatch.setattr(n8n_client, "call_flow", _flow)

    body = {"origin": "Mumbai", "destination": "Tokyo", "travel_dates": {"start": "2026-04-10"}}
    r1 = await intel._flights({}, body)
    r2 = await intel._flights({}, body)

    assert r1[1] == "n8n"
    assert r2[1] == "n8n-cached"          # second call served from cache
    assert calls["n"] == 1                # n8n hit only once
    assert r2[0]["flights_data"]["cheapest_price"] == 700

    await cache.invalidate_prefix("intel:")


async def test_all_flows_are_cached(monkeypatch):
    """Every non-flight flow caches its non-empty result (protects Apify/Geoapify)."""
    from backend.cache.ttl_cache import get_cache
    cache = await get_cache()
    await cache.invalidate_prefix("intel:")

    calls = {"n": 0}

    async def _flow(flow, body, **kw):
        calls["n"] += 1
        return {
            "get_places": {"places": [{"name": "Senso-ji"}]},
            "get_food": {"restaurants": [{"name": "Ichiran"}]},
            "get_stays": {"hotels": [{"name": "Hotel A"}]},
            "get_logistics": {"weather": [{"day_number": 1}], "events": []},
            "scrape_intel": {"intel_md": "## tips"},
        }.get(flow, {})

    monkeypatch.setattr(n8n_client, "call_flow", _flow)
    body = {"destination": "Tokyo", "travel_dates": {"start": "2026-04-10", "end": "2026-04-13"}, "interests": []}

    for fn, first_src in [
        (intel._places, "n8n"), (intel._food, "n8n"), (intel._stays, "n8n"),
        (intel._logistics, "n8n"), (intel._scrape, "n8n"),
    ]:
        calls["n"] = 0
        a = await fn({}, body)
        b = await fn({}, body)
        assert a[1] == first_src
        assert b[1] == "n8n-cached", f"{fn.__name__} did not cache"
        assert calls["n"] == 1, f"{fn.__name__} hit n8n twice"

    await cache.invalidate_prefix("intel:")


async def test_empty_flow_result_is_not_cached(monkeypatch):
    """An empty n8n response must NOT be cached, so a later good call can succeed."""
    from backend.cache.ttl_cache import get_cache
    cache = await get_cache()
    await cache.invalidate_prefix("intel:")

    state = {
        "destination": "Tokyo", "start_date": "2026-04-10", "end_date": "2026-04-13",
        "preferences": {}, "user_entities": {},
    }

    async def _empty(flow, body, **kw):
        return {"places": []}
    monkeypatch.setattr(n8n_client, "call_flow", _empty)

    import backend.agents.workers as W
    async def _pw(s): return {"places_data": [{"name": "FallbackShrine"}]}
    monkeypatch.setattr(W, "places_worker", _pw)

    body = {"destination": "Tokyo", "travel_dates": {"start": "2026-04-10", "end": "2026-04-13"}, "interests": []}
    out, src = await intel._places(state, body)
    assert src == "fallback"
    assert out["places_data"][0]["name"] == "FallbackShrine"
    # nothing cached for this key
    assert await cache.get(intel._cache_key("get_places", body)) is None

    await cache.invalidate_prefix("intel:")


# ── Intent detection (whole-word, no substring false positives) ───────────────

def test_intent_detection_word_boundaries():
    assert _detect_intents("a nice hotel please") == {"stays"}          # 'hot' must NOT match
    assert "flights" in _detect_intents("cheap flights to Rome")
    assert _detect_intents("things to do") == {"places"}
    assert _detect_intents("great food and events") == {"food", "events"}


# ── Route detection ───────────────────────────────────────────────────────────

async def test_detect_route_uses_entity_destination():
    route = await detect_route("where should I eat?", {"destination": "Tokyo"})
    assert route.destination == "Tokyo"
    assert route.domains == ["food"]
    assert route.is_live is True


async def test_detect_route_default_domains_when_no_intent():
    route = await detect_route("tell me about it", {"destination": "Kyoto"})
    assert route.destination == "Kyoto"
    assert set(route.domains) == {"places", "food", "scrape"}


async def test_detect_route_no_destination_is_not_live():
    route = await detect_route("hello there", {})
    assert route.destination is None
    assert route.is_live is False


# ── gather_live fallback flags (drive the disclaimer) ─────────────────────────

async def test_gather_live_flags_fallback(monkeypatch):
    async def _disabled(flow, body, **kw):
        raise n8n_client.N8nDisabledError("off")
    monkeypatch.setattr(n8n_client, "call_flow", _disabled)

    import backend.agents.workers as W
    async def _food(s):   return {"food_data": [{"name": "FallbackRamen"}]}
    async def _places(s): return {"places_data": [{"name": "FallbackShrine"}]}
    monkeypatch.setattr(W, "food_worker", _food)
    monkeypatch.setattr(W, "places_worker", _places)

    res = await gather_live("Tokyo", ["food", "places"], {})
    assert res.any_fallback is True
    assert res.all_fallback is True
    assert "FallbackRamen" in res.context_md
    assert "FallbackShrine" in res.context_md
    assert set(res.sources.values()) == {"fallback"}


async def test_gather_live_marks_n8n_source(monkeypatch):
    async def _flow(flow, body, **kw):
        return {"get_food": {"restaurants": [{"name": "Ichiran"}]}}.get(flow, {})
    monkeypatch.setattr(n8n_client, "call_flow", _flow)

    res = await gather_live("Tokyo", ["food"], {})
    assert res.any_fallback is False
    assert res.sources.get("food") == "n8n"
    assert "Ichiran" in res.context_md

from dataclasses import fields

import pytest

import backend.tools.places_tool as places_module
from backend.config import get_settings
from backend.tools.places_tool import Attraction, UNAVAILABLE_SOURCE, PlacesTool


@pytest.mark.asyncio
async def test_places_tool_parses_opentripmap(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "opentripmap_api_key", "test-key")
    monkeypatch.setattr(settings, "opentripmap_url", "https://api.opentripmap.com/0.1/en")

    async def fake_geocode_city(city):
        assert city == "Tokyo"
        return 35.6895, 139.6917

    async def fake_cached_get(url, params=None, cache_key=None, ttl=None, **kwargs):
        if url.endswith("/places/radius"):
            assert params["apikey"] == "test-key"
            return [
                {
                    "xid": "W123",
                    "name": "Senso-ji",
                    "kinds": "religion,historic,architecture",
                    "point": {"lon": 139.7967, "lat": 35.7148},
                    "dist": 4200,
                },
                {
                    "xid": "W_EMPTY",
                    "name": "",
                    "kinds": "museums",
                    "point": {"lon": 139.7, "lat": 35.6},
                },
            ], False

        if "/places/xid/W123" in url:
            return {
                "xid": "W123",
                "name": "Senso-ji",
                "kinds": "religion,historic,architecture",
                "wikipedia_extracts": {
                    "text": "Senso-ji is an ancient Buddhist temple in Tokyo."
                },
            }, False

        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(places_module, "geocode_city", fake_geocode_city)
    tool = PlacesTool()
    monkeypatch.setattr(tool, "_cached_get", fake_cached_get)

    result = await tool.run(city="Tokyo", limit=3, interests=["culture"])

    assert result.ok is True
    assert result.source == "OpenTripMap"
    assert result.cached is False
    assert result.data.city == "Tokyo"
    assert result.data.total_found == 1
    assert len(result.data.places) == 1

    place = result.data.places[0]
    assert isinstance(place, Attraction)
    assert {field.name for field in fields(Attraction)} == {
        "name",
        "category",
        "area",
        "lat",
        "lng",
        "description",
        "est_cost_usd",
        "duration_hours",
        "xid",
    }
    assert place.name == "Senso-ji"
    assert place.category == "landmark"
    assert place.lat == 35.7148
    assert place.lng == 139.7967
    assert place.est_cost_usd == 0.0
    assert place.duration_hours > 0
    assert place.xid == "W123"
    assert "Buddhist temple" in place.description


@pytest.mark.asyncio
async def test_places_tool_blank_key_returns_empty(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "opentripmap_api_key", "")

    async def fail_cached_get(*args, **kwargs):
        raise AssertionError("OpenTripMap should not be called without an API key")

    tool = PlacesTool()
    monkeypatch.setattr(tool, "_cached_get", fail_cached_get)

    result = await tool.run(city="Tokyo")

    # No fabricated data — honest empty result.
    assert result.ok is True
    assert result.source == UNAVAILABLE_SOURCE
    assert result.data.city == "Tokyo"
    assert result.data.total_found == 0
    assert result.data.places == []

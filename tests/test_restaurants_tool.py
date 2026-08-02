from types import SimpleNamespace

from backend.tools import restaurants_tool
from backend.tools.restaurants_tool import RestaurantsTool


async def test_restaurants_tool_parses_geoapify_response(monkeypatch):
    tool = RestaurantsTool()

    async def fake_geocode(city):
        assert city == "Tokyo"
        return 35.6895, 139.6917

    async def fake_cached_get(url, params=None, headers=None, cache_key=None, ttl=None):
        assert url == "https://api.geoapify.com/v2/places"
        assert params["categories"] == "catering.restaurant"
        assert params["filter"] == "circle:139.6917,35.6895,10000"
        assert params["bias"] == "proximity:139.6917,35.6895"
        assert params["limit"] == 12
        assert params["apiKey"] == "test-key"
        assert headers is None
        assert cache_key.startswith("restaurants:tokyo:restaurant")
        assert ttl == tool.default_ttl
        return {
            "features": [
                {
                    "type": "Feature",
                    "properties": {
                        "place_id": "geo123",
                        "name": "Sakura Vegan Sushi",
                        "categories": [
                            "catering.restaurant",
                            "catering.restaurant.sushi",
                            "catering.restaurant.vegan",
                        ],
                        "address_line2": "Shibuya, Tokyo",
                        "district": "Shibuya",
                        "city": "Tokyo",
                        "lat": 35.6595,
                        "lon": 139.7005,
                    },
                    "geometry": {
                        "type": "Point",
                        "coordinates": [139.7005, 35.6595],
                    },
                }
            ]
        }, False

    monkeypatch.setattr(restaurants_tool, "geocode_city", fake_geocode)
    monkeypatch.setattr(
        "backend.config.get_settings",
        lambda: SimpleNamespace(geoapify_api_key="test-key"),
    )
    monkeypatch.setattr(tool, "_cached_get", fake_cached_get)

    result = await tool.run(city="Tokyo")

    assert result.ok is True
    assert result.source == "Geoapify"
    assert result.cached is False
    assert result.data.city == "Tokyo"
    assert result.data.total_found == 1
    assert len(result.data.restaurants) >= 1

    restaurant = result.data.restaurants[0]
    assert restaurant.name == "Sakura Vegan Sushi"
    assert restaurant.cuisine == "Sushi"
    assert restaurant.area == "Shibuya, Tokyo"
    assert restaurant.lat == 35.6595
    assert restaurant.lng == 139.7005
    assert restaurant.price_level == 0
    assert restaurant.est_cost_usd == 25.0
    assert restaurant.rating == 0.0
    assert restaurant.dietary_tags == ["vegan"]
    assert restaurant.fsq_id == "geo123"


async def test_restaurants_tool_blank_key_graceful(monkeypatch):
    tool = RestaurantsTool()

    async def fail_cached_get(*args, **kwargs):
        raise AssertionError("_cached_get should not be called when key is blank")

    monkeypatch.setattr(
        "backend.config.get_settings",
        lambda: SimpleNamespace(geoapify_api_key=""),
    )
    monkeypatch.setattr(tool, "_cached_get", fail_cached_get)

    result = await tool.run(city="Paris")

    # No fabricated data — honest empty result.
    assert result.ok is True
    assert result.source == "unavailable (no live restaurants — GEOAPIFY_API_KEY missing or API unreachable)"
    assert result.data.city == "Paris"
    assert result.data.restaurants == []

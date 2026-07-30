from types import SimpleNamespace

import pytest

import backend.tools.hotels_tool as hotels_module
from backend.tools.hotels_tool import ESTIMATED_SOURCE, HotelsTool


def _settings(token: str = "test-token"):
    return SimpleNamespace(
        travelpayouts_token=token,
        travelpayouts_marker="test-marker",
        travelpayouts_url="https://api.travelpayouts.com",
    )


@pytest.mark.asyncio
async def test_hotellook_json_parses_and_sorts(monkeypatch):
    monkeypatch.setattr(hotels_module, "get_settings", lambda: _settings())
    tool = HotelsTool()

    async def fake_cached_get(url, params=None, cache_key=None, ttl=None, **kwargs):
        if url.endswith("/lookup.json"):
            return {
                "results": {
                    "locations": [
                        {"fullName": "Tokyo, Japan", "name": "Tokyo"},
                    ],
                },
            }, False

        return [
            {
                "hotelName": "Tokyo Premium Stay",
                "priceAvg": 210,
                "stars": 4,
                "rating": 8.9,
                "location": {"name": "Shinjuku", "geo": {"lat": 35.6938, "lon": 139.7034}},
                "hotelId": "tokyo-premium",
            },
            {
                "hotelName": "Tokyo Central Inn",
                "priceFrom": "95.50",
                "stars": 3,
                "rating": 8.1,
                "location": {"name": "Ginza", "geo": {"lat": "35.6717", "lon": "139.7650"}},
                "hotelId": 12345,
            },
        ], False

    monkeypatch.setattr(tool, "_cached_get", fake_cached_get)

    result = await tool.run(city="Tokyo", check_in="2025-06-15", check_out="2025-06-20")

    assert result.ok is True
    assert result.source == "Hotellook"
    assert len(result.data.hotels) >= 1

    prices = [hotel.price_per_night_usd for hotel in result.data.hotels]
    assert prices == sorted(prices)

    hotel = result.data.hotels[0]
    assert hotel.name == "Tokyo Central Inn"
    assert hotel.area == "Ginza"
    assert hotel.price_per_night_usd == 95.5
    assert hotel.stars == 3.0
    assert hotel.rating == 8.1
    assert hotel.lat == 35.6717
    assert hotel.lng == 139.765
    assert hotel.hotel_id == "12345"


@pytest.mark.asyncio
async def test_blank_token_returns_estimated_hotels(monkeypatch):
    monkeypatch.setattr(hotels_module, "get_settings", lambda: _settings(token=""))
    tool = HotelsTool()

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("_cached_get should not be called without a token")

    monkeypatch.setattr(tool, "_cached_get", fail_if_called)

    result = await tool.run(
        city="Tokyo",
        check_in="2025-06-15",
        check_out="2025-06-20",
        tier="budget",
        max_price_usd=75,
    )

    assert result.ok is True
    assert result.source == ESTIMATED_SOURCE
    assert result.data.hotels
    assert all(hotel.price_per_night_usd <= 75 for hotel in result.data.hotels)
    assert all("Tokyo" in hotel.name for hotel in result.data.hotels)

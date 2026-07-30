from types import SimpleNamespace

import pytest

from backend.tools.flights_tool import FlightsTool, FlightOffer, UNAVAILABLE_SOURCE


@pytest.mark.asyncio
async def test_flights_tool_parses_travelpayouts_offers(monkeypatch):
    import backend.config

    monkeypatch.setattr(
        backend.config,
        "get_settings",
        lambda: SimpleNamespace(
            travelpayouts_token="test-token",
            travelpayouts_url="https://api.travelpayouts.com",
        ),
    )

    tool = FlightsTool()

    async def fake_cached_get(url, params=None, headers=None, cache_key=None, ttl=None):
        assert url == "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
        assert params["origin"] == "BOM"
        assert params["destination"] == "TYO"
        assert params["departure_at"] == "2025-06-15"
        assert params["currency"] == "usd"
        assert params["one_way"] == "true"
        assert headers == {"X-Access-Token": "test-token"}
        return {
            "data": [
                {
                    "price": 512.4,
                    "airline": "AI",
                    "flight_number": 131,
                    "departure_at": "2025-06-15T08:00:00+05:30",
                    "return_at": None,
                    "transfers": 1,
                    "link": "/search/BOM1506TYO1",
                },
                {
                    "price": 730,
                    "airline": "JL",
                    "flight_number": "752",
                    "departure_at": "2025-06-15T22:10:00+05:30",
                    "transfers": 0,
                    "link": "https://www.aviasales.com/search/BOM1506TYO2",
                },
            ]
        }, False

    monkeypatch.setattr(tool, "_cached_get", fake_cached_get)

    result = await tool.run(
        origin="Mumbai",
        destination="Tokyo",
        depart_date="2025-06-15",
    )

    assert result.ok is True
    assert result.source == "Travelpayouts"
    assert result.data.origin_iata == "BOM"
    assert result.data.destination_iata == "TYO"
    assert len(result.data.offers) >= 1
    assert isinstance(result.data.offers[0], FlightOffer)
    assert result.data.cheapest_price > 0
    assert result.data.cheapest_price == 512.4
    assert result.data.offers[0].deep_link.startswith("https://www.aviasales.com/")


@pytest.mark.asyncio
async def test_flights_tool_unknown_city_degrades_gracefully(monkeypatch):
    import backend.config

    monkeypatch.setattr(
        backend.config,
        "get_settings",
        lambda: SimpleNamespace(
            travelpayouts_token="test-token",
            travelpayouts_url="https://api.travelpayouts.com",
        ),
    )

    result = await FlightsTool().run(
        origin="Atlantis",
        destination="Tokyo",
        depart_date="2025-06-15",
    )

    assert result.ok is True
    assert result.source == UNAVAILABLE_SOURCE
    assert result.data.offers == []
    assert result.data.cheapest_price == 0.0
    assert result.data.note

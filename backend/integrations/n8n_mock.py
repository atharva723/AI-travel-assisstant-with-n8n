"""
backend/integrations/n8n_mock.py
---------------------------------
Canonical mock of the consolidated JSON that the n8n `get_dynamic_travel_intel`
webhook returns. This is the SINGLE SOURCE OF TRUTH for the response contract:

  - the real n8n "Merge/Code" node must emit this shape,
  - the intel node (`backend/agents/intel.py`) maps this shape onto ItineraryState,
  - tests and offline mode use it so the app runs with zero n8n setup.

Every top-level key maps 1:1 onto an ItineraryState key, and each item mirrors the
corresponding in-process tool dataclass, so the planner/validator need no changes:

  places      -> places_data      (mirrors PlacesTool.Attraction)
  restaurants -> food_data         (mirrors RestaurantsTool.Restaurant)
  hotels      -> lodging_data      (mirrors HotelsTool.Hotel)
  flights     -> flights_data      (mirrors FlightsTool.FlightsResult)
  events      -> events_data       (mirrors EventsTool.Event, subset)
  weather     -> weather_data      (mirrors WeatherAgent day dicts)
  budget      -> (validator may prefer this over its own estimate)
  intel_md    -> (planner may use as extra destination knowledge)
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from backend.agents.tool_schemas import TravelIntelParams

# Per-city neighbourhood pools for believable mock data.
_AREAS = {
    "tokyo":     ["Shinjuku", "Asakusa", "Shibuya", "Ginza", "Harajuku"],
    "paris":     ["Le Marais", "Saint-Germain", "Montmartre", "Latin Quarter"],
    "london":    ["Covent Garden", "Southwark", "Shoreditch", "Westminster"],
    "new york":  ["Midtown", "Lower Manhattan", "Brooklyn", "SoHo"],
    "bangkok":   ["Sukhumvit", "Old Town", "Riverside", "Silom"],
}


def _areas(city: str) -> list[str]:
    return _AREAS.get(city.lower(), ["City Centre", "Old Town", "Waterfront", "Market District"])


def _trip_days(start: str, end: str) -> list[str]:
    try:
        s = date.fromisoformat(start)
        e = date.fromisoformat(end)
        n = max(1, (e - s).days)
    except Exception:
        s, n = date.today(), 3
    return [(s + timedelta(days=i)).isoformat() for i in range(n)]


def mock_intel_payload(params: TravelIntelParams) -> dict:
    """Build a realistic consolidated intel payload for the given params."""
    dest = params.destination
    areas = _areas(dest)
    days = _trip_days(params.travel_dates.start, params.travel_dates.end)
    cur = params.budget_currency or "USD"

    places = [
        {
            "name": f"{dest} National Museum",
            "category": "museum", "area": areas[0],
            "lat": 0.0, "lng": 0.0,
            "description": f"Flagship museum in {areas[0]}.",
            "est_cost_usd": 15.0, "duration_hours": 2.0, "xid": "mock_p1",
        },
        {
            "name": f"{areas[1]} Historic Quarter",
            "category": "attraction", "area": areas[1],
            "lat": 0.0, "lng": 0.0,
            "description": f"Old streets and landmarks in {areas[1]}.",
            "est_cost_usd": 0.0, "duration_hours": 1.5, "xid": "mock_p2",
        },
        {
            "name": f"{areas[2]} Central Park",
            "category": "park", "area": areas[2],
            "lat": 0.0, "lng": 0.0,
            "description": f"Green space to unwind in {areas[2]}.",
            "est_cost_usd": 0.0, "duration_hours": 1.0, "xid": "mock_p3",
        },
    ]

    restaurants = [
        {
            "name": f"{areas[0]} Kitchen", "cuisine": "local", "area": areas[0],
            "lat": 0.0, "lng": 0.0, "price_level": 2, "est_cost_usd": 25.0,
            "rating": 4.5, "dietary_tags": ["vegetarian"], "fsq_id": "mock_r1",
        },
        {
            "name": f"{areas[1]} Bistro", "cuisine": "international", "area": areas[1],
            "lat": 0.0, "lng": 0.0, "price_level": 3, "est_cost_usd": 45.0,
            "rating": 4.2, "dietary_tags": [], "fsq_id": "mock_r2",
        },
    ]

    hotels = [
        {
            "name": f"{dest} Central Hotel", "area": areas[0],
            "price_per_night_usd": 120.0, "stars": 4.0, "rating": 8.6,
            "lat": 0.0, "lng": 0.0, "hotel_id": "mock_h1",
        },
        {
            "name": f"{areas[2]} Boutique Stay", "area": areas[2],
            "price_per_night_usd": 95.0, "stars": 3.0, "rating": 8.1,
            "lat": 0.0, "lng": 0.0, "hotel_id": "mock_h2",
        },
    ]

    flights = {}
    if params.origin:
        flights = {
            "origin": params.origin, "destination": dest,
            "origin_iata": "", "destination_iata": "",
            "currency": cur.lower(), "cheapest_price": 480.0,
            "offers": [
                {
                    "price": 480.0, "airline": "Mock Air",
                    "depart_date": params.travel_dates.start,
                    "return_date": params.travel_dates.end,
                    "transfers": 0, "flight_number": "MK101",
                    "deep_link": "https://example.com/flight",
                }
            ],
            "note": "mock fares",
        }

    events = [
        {
            "name": f"{dest} Food Festival",
            "date": days[0] if days else params.travel_dates.start,
            "time": "18:00", "venue": f"{areas[0]} Square", "area": areas[0],
            "city": dest, "category": "event", "genre": "Food & Culture",
            "price_min_usd": 0.0,
        }
    ]

    weather = []
    for i, d in enumerate(days):
        rainy = (i % 3 == 2)
        weather.append({
            "day_number": i + 1, "date": d,
            "temp_max_c": 24.0, "temp_min_c": 17.0,
            "condition": "Light rain" if rainy else "Partly cloudy",
            "emoji": "🌧️" if rainy else "⛅",
            "precipitation_prob": 70 if rainy else 15,
            "uv_index": 5.0, "is_rainy": rainy, "is_hot": False,
            "planner_note": (
                "Rain expected — prioritise indoor attractions"
                if rainy else "Good conditions — ideal for outdoor exploration"
            ),
        })

    nightly = hotels[0]["price_per_night_usd"] if hotels else 100.0
    n_days = max(1, len(days))
    mid = nightly * n_days + 40 * n_days + 30 * n_days + (flights.get("cheapest_price", 0) if flights else 0)
    budget = {
        "currency": cur,
        "low": round(mid * 0.75, 2),
        "mid": round(mid, 2),
        "high": round(mid * 1.4, 2),
        "breakdown": {
            "accommodation": round(nightly * n_days, 2),
            "food": round(40 * n_days, 2),
            "activities": round(30 * n_days, 2),
            "flights": flights.get("cheapest_price", 0.0) if flights else 0.0,
        },
    }

    intel_md = (
        f"## Local vibes — {dest}\n"
        f"- Base yourself around **{areas[0]}** for transit access.\n"
        f"- **{areas[1]}** is best for an early-morning stroll before crowds.\n"
        f"- Locals recommend street food near **{areas[0]}** in the evening.\n"
    )

    return {
        "destination": dest,
        "origin": params.origin,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "mock",
        "places": places,
        "restaurants": restaurants,
        "hotels": hotels,
        "flights": flights,
        "events": events,
        "weather": weather,
        "budget": budget,
        "intel_md": intel_md,
    }

"""
backend/tools/__init__.py
──────────────────────────
Real, live travel-data tools exported from a single namespace.

All tools call free public APIs (no mock data):
    WeatherTool     → Open-Meteo
    CurrencyTool    → Frankfurter (ECB)
    EventsTool      → Ticketmaster
    PlacesTool      → OpenTripMap
    RestaurantsTool → Geoapify (OpenStreetMap)
    FlightsTool     → Travelpayouts / Aviasales
    HotelsTool      → Hotellook

Each tool exposes:
    tool.execute(**kwargs) -> ToolResult  (timed, cached, error-handled)
    tool.run(**kwargs)     -> ToolResult  (raw, no wrapping)
"""

from backend.tools.base import BaseTravelTool, ToolResult, GeocodingError, geocode_city
from backend.tools.weather_tool     import WeatherTool
from backend.tools.currency_tool    import CurrencyTool
from backend.tools.events_tool      import EventsTool
from backend.tools.places_tool      import PlacesTool
from backend.tools.restaurants_tool import RestaurantsTool
from backend.tools.flights_tool     import FlightsTool
from backend.tools.hotels_tool      import HotelsTool

__all__ = [
    "BaseTravelTool",
    "ToolResult",
    "GeocodingError",
    "geocode_city",
    "WeatherTool",
    "CurrencyTool",
    "EventsTool",
    "PlacesTool",
    "RestaurantsTool",
    "FlightsTool",
    "HotelsTool",
]
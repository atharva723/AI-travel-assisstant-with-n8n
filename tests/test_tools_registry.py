"""Tool registry — all real (live-API) tools are exported."""

import backend.tools as tools

REAL_TOOLS = (
    "WeatherTool", "CurrencyTool", "EventsTool",
    "PlacesTool", "RestaurantsTool", "FlightsTool", "HotelsTool",
)


def test_all_real_tools_are_exported():
    for name in REAL_TOOLS:
        assert hasattr(tools, name), f"{name} should be exported"

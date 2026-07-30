"""
backend/agents/weather_agent.py
---------------------------------
WeatherAgent — fetches Open-Meteo forecasts for every trip day.

Produces a structured list of daily weather dicts that PlannerAgent uses
to make weather-aware scheduling decisions:
  - Rain → schedule indoor attractions (museums, galleries, malls)
  - High UV → schedule outdoor activities in morning, rest midday
  - Comfortable → maximise outdoor time
"""

import asyncio
from datetime import date, timedelta

import structlog

from backend.agents.state import (
    ItineraryState,
    logline,
    trip_duration,
)

logger = structlog.get_logger(__name__)

# WMO code → travel-friendly label
_WMO_LABEL = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Foggy", 48: "Icy fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
    61: "Light rain", 63: "Moderate rain", 65: "Heavy rain",
    71: "Light snow", 73: "Moderate snow", 75: "Heavy snow",
    80: "Rain showers", 81: "Heavy showers", 82: "Violent showers",
    95: "Thunderstorm", 96: "Thunderstorm + hail",
}

_WMO_EMOJI = {
    0: "☀️", 1: "🌤️", 2: "⛅", 3: "☁️",
    45: "🌫️", 48: "🌫️",
    51: "🌦️", 53: "🌦️", 55: "🌧️",
    61: "🌧️", 63: "🌧️", 65: "🌧️",
    71: "🌨️", 73: "🌨️", 75: "❄️",
    80: "🌧️", 81: "⛈️", 82: "⛈️",
    95: "⛈️", 96: "⛈️",
}

_RAINY_CODES = {51, 53, 55, 61, 63, 65, 80, 81, 82, 95, 96, 99}
_HOT_THRESHOLD_C = 32
_UV_HIGH = 7


def _indoor_recommendation(code: int, temp_c: float, uv: float) -> str:
    if code in _RAINY_CODES:
        return "Rain expected — prioritise indoor attractions (museums, galleries, malls)"
    if temp_c >= _HOT_THRESHOLD_C:
        return "Hot day — schedule outdoor activities before 10am and after 5pm"
    if uv >= _UV_HIGH:
        return "High UV — use sunscreen, bring hats, limit midday sun exposure"
    return "Good conditions — ideal for outdoor exploration"


async def _geocode(destination: str) -> tuple[float, float]:
    """Geocode destination using Open-Meteo geocoding API."""
    from backend.tools.base import geocode_city
    try:
        return await geocode_city(destination)
    except Exception:
        # Fallback to hardcoded coords for common cities
        fallback = {
            "tokyo": (35.6895, 139.6917), "paris": (48.8566, 2.3522),
            "london": (51.5074, -0.1278), "new york": (40.7128, -74.0060),
            "rome": (41.9028, 12.4964), "barcelona": (41.3851, 2.1734),
            "dubai": (25.2048, 55.2708), "singapore": (1.3521, 103.8198),
            "sydney": (-33.8688, 151.2093), "bangkok": (13.7563, 100.5018),
        }
        key = destination.lower()
        return fallback.get(key, (0.0, 0.0))


async def weather_agent_node(state: ItineraryState) -> ItineraryState:
    """LangGraph node — async. Fetches per-day weather for the trip."""
    agent       = "WeatherAgent"
    destination = state.get("destination", "")
    logs        = [logline(agent, f"fetching weather for {destination}")]

    try:
        import httpx
        from datetime import date as date_cls

        start_str = state.get("start_date", "")
        end_str   = state.get("end_date", "")

        start = date_cls.fromisoformat(start_str)
        end   = date_cls.fromisoformat(end_str)
        days  = max(1, (end - start).days)

        # Limit to 16-day Open-Meteo forecast window
        today = date_cls.today()
        forecast_start = start
        beyond_forecast = (start - today).days > 16

        if beyond_forecast:
            # Trip is too far in the future for a real forecast —
            # generate climatological estimates based on destination
            logs.append(logline(
                agent,
                f"trip is {(start - today).days}d away — using historical climate estimates",
            ))
            weather_data = _climate_estimates(destination, start, days)
            return {"weather_data": weather_data, "agent_log": logs}

        lat, lng = await _geocode(destination)

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude":    lat,
                    "longitude":   lng,
                    "daily": [
                        "temperature_2m_max",
                        "temperature_2m_min",
                        "weathercode",
                        "precipitation_sum",
                        "precipitation_probability_max",
                        "windspeed_10m_max",
                        "uv_index_max",
                        "sunrise",
                        "sunset",
                    ],
                    "timezone":      "auto",
                    "forecast_days": min(days, 16),
                },
            )
            resp.raise_for_status()
            raw = resp.json().get("daily", {})

        weather_data: list[dict] = []
        dates       = raw.get("time", [])
        temps_max   = raw.get("temperature_2m_max", [])
        temps_min   = raw.get("temperature_2m_min", [])
        codes       = raw.get("weathercode", [])
        precip      = raw.get("precipitation_sum", [])
        precip_prob = raw.get("precipitation_probability_max", [])
        wind        = raw.get("windspeed_10m_max", [])
        uv          = raw.get("uv_index_max", [])
        sunrises    = raw.get("sunrise", [])
        sunsets     = raw.get("sunset", [])

        for i in range(min(days, len(dates))):
            code    = int(codes[i]) if i < len(codes) else 1
            t_max   = float(temps_max[i]) if i < len(temps_max) else 25.0
            t_min   = float(temps_min[i]) if i < len(temps_min) else 18.0
            uv_val  = float(uv[i]) if i < len(uv) else 5.0
            pr      = float(precip[i]) if i < len(precip) else 0.0
            pr_prob = int(precip_prob[i]) if i < len(precip_prob) else 0
            ws      = float(wind[i]) if i < len(wind) else 10.0

            def _hhmm(s: str) -> str:
                try:
                    return s.split("T")[1][:5] if "T" in s else s
                except Exception:
                    return "06:00"

            weather_data.append({
                "day_number":             i + 1,
                "date":                   dates[i],
                "temp_max_c":             round(t_max, 1),
                "temp_min_c":             round(t_min, 1),
                "temp_max_f":             round(t_max * 9/5 + 32, 1),
                "temp_min_f":             round(t_min * 9/5 + 32, 1),
                "condition":              _WMO_LABEL.get(code, "Variable"),
                "emoji":                  _WMO_EMOJI.get(code, "🌡️"),
                "precipitation_mm":       round(pr, 1),
                "precipitation_prob":     pr_prob,
                "wind_kmh":               round(ws, 1),
                "uv_index":               round(uv_val, 1),
                "sunrise":                _hhmm(sunrises[i]) if i < len(sunrises) else "06:00",
                "sunset":                 _hhmm(sunsets[i]) if i < len(sunsets) else "18:00",
                "is_rainy":               code in _RAINY_CODES,
                "is_hot":                 t_max >= _HOT_THRESHOLD_C,
                "planner_note":           _indoor_recommendation(code, t_max, uv_val),
            })

        logs.append(logline(
            agent,
            f"fetched {len(weather_data)} days — "
            f"{sum(1 for d in weather_data if d['is_rainy'])} rainy, "
            f"{sum(1 for d in weather_data if d['is_hot'])} hot",
        ))

        return {"weather_data": weather_data, "agent_log": logs}

    except Exception as exc:
        logger.exception("weather_agent_error", error=str(exc))
        logs.append(logline(
            agent,
            f"weather fetch failed ({exc}) — using generic estimates",
        ))
        days = trip_duration(state)
        from datetime import date as date_cls
        start = date_cls.fromisoformat(state.get("start_date", date_cls.today().isoformat()))
        return {
            "weather_data": _climate_estimates(destination, start, days),
            "agent_log": logs,
        }


def _climate_estimates(destination: str, start: "date", days: int) -> list[dict]:
    """
    Return generic climate estimates when real forecast is unavailable.
    Uses rough seasonal averages for known destinations.
    """
    from datetime import timedelta

    # Month-based temp estimates (very rough)
    month = start.month
    tropical = destination.lower() in {"bangkok", "singapore", "dubai", "bali"}
    temperate = destination.lower() in {"london", "paris", "new york", "rome", "barcelona"}

    if tropical:
        t_max, t_min = 32.0, 25.0
        code = 63 if month in (6, 7, 8, 9, 10) else 2
    elif temperate:
        seasonal = {1:7, 2:8, 3:12, 4:16, 5:20, 6:24, 7:26, 8:25, 9:21, 10:16, 11:10, 12:7}
        t_max = float(seasonal.get(month, 18))
        t_min = t_max - 8
        code  = 63 if month in (11, 12, 1, 2) else 1
    else:
        t_max, t_min, code = 22.0, 14.0, 2

    weather = []
    for i in range(days):
        d = start + timedelta(days=i)
        weather.append({
            "day_number":         i + 1,
            "date":               d.isoformat(),
            "temp_max_c":         t_max,
            "temp_min_c":         t_min,
            "temp_max_f":         round(t_max * 9/5 + 32, 1),
            "temp_min_f":         round(t_min * 9/5 + 32, 1),
            "condition":          _WMO_LABEL.get(code, "Partly cloudy"),
            "emoji":              _WMO_EMOJI.get(code, "⛅"),
            "precipitation_mm":   5.0 if code in _RAINY_CODES else 0.0,
            "precipitation_prob": 60 if code in _RAINY_CODES else 10,
            "wind_kmh":           15.0,
            "uv_index":           6.0,
            "sunrise":            "06:30",
            "sunset":             "18:30",
            "is_rainy":           code in _RAINY_CODES,
            "is_hot":             t_max >= _HOT_THRESHOLD_C,
            "planner_note":       _indoor_recommendation(code, t_max, 6.0),
        })
    return weather
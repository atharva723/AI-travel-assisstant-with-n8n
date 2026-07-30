"""
backend/tools/weather_tool.py
──────────────────────────────
Real-time weather forecasts via Open-Meteo API.
  • Free, no API key required
  • Supports 16-day hourly and daily forecasts
  • Returns structured daily summaries with travel-relevant fields
  • Cached 30 minutes (weather changes but not constantly)
  • Geocoding via Open-Meteo's own geocoding endpoint

API docs: https://open-meteo.com/en/docs
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from pydantic import BaseModel, Field, field_validator

from backend.tools.base import BaseTravelTool, GeocodingError, ToolResult, geocode_city

# WMO weather code → human-readable condition
_WMO_CODES: dict[int, str] = {
    0:  "Clear sky",
    1:  "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Icy fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow",
    77: "Snow grains",
    80: "Slight showers", 81: "Moderate showers", 82: "Violent showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm w/ slight hail", 99: "Thunderstorm w/ heavy hail",
}

_WMO_EMOJI: dict[int, str] = {
    0: "☀️", 1: "🌤️", 2: "⛅", 3: "☁️",
    45: "🌫️", 48: "🌫️",
    51: "🌦️", 53: "🌦️", 55: "🌧️",
    61: "🌧️", 63: "🌧️", 65: "🌧️",
    71: "🌨️", 73: "🌨️", 75: "❄️",
    80: "🌦️", 81: "🌧️", 82: "⛈️",
    95: "⛈️", 96: "⛈️", 99: "⛈️",
}

def _wmo_label(code: int) -> str:
    return _WMO_CODES.get(code, f"Unknown ({code})")

def _wmo_emoji(code: int) -> str:
    # Find nearest matching code
    if code in _WMO_EMOJI:
        return _WMO_EMOJI[code]
    return "🌡️"

def _travel_advice(code: int, uv: float, wind: float) -> str:
    """Return a one-line travel note based on conditions."""
    notes = []
    if code in (61, 63, 65, 80, 81, 82):
        notes.append("Bring an umbrella")
    if code in (71, 73, 75, 85, 86):
        notes.append("Dress warmly, snow expected")
    if code in (95, 96, 99):
        notes.append("Thunderstorm — limit outdoor activities")
    if uv >= 8:
        notes.append("Very high UV — sunscreen essential")
    elif uv >= 6:
        notes.append("High UV — apply sunscreen")
    if wind >= 40:
        notes.append("Strong winds")
    return ". ".join(notes) if notes else "Good conditions for sightseeing"


# ── Pydantic models ───────────────────────────────────────────────────────────

class WeatherRequest(BaseModel):
    city: str = Field(..., min_length=1, max_length=100)
    days: int = Field(default=7, ge=1, le=16)
    start_date: date | None = None

    @field_validator("city")
    @classmethod
    def strip_city(cls, v: str) -> str:
        return v.strip()


@dataclass
class DayForecast:
    date: str
    day_of_week: str
    temp_max_c: float
    temp_min_c: float
    temp_max_f: float
    temp_min_f: float
    condition: str
    emoji: str
    precipitation_mm: float
    precipitation_probability: int
    wind_speed_kmh: float
    uv_index: float
    sunrise: str
    sunset: str
    travel_advice: str


@dataclass
class WeatherForecast:
    city: str
    country: str | None
    latitude: float
    longitude: float
    timezone: str
    days: list[DayForecast]
    generated_at: str


# ── Tool ──────────────────────────────────────────────────────────────────────

class WeatherTool(BaseTravelTool):
    tool_name   = "weather"
    source_name = "Open-Meteo"
    default_ttl = 1800  # 30 minutes

    BASE_URL       = "https://api.open-meteo.com/v1/forecast"
    GEOCODE_URL    = "https://geocoding-api.open-meteo.com/v1/search"

    async def run(self, **kwargs) -> ToolResult:
        req = WeatherRequest(**kwargs)
        return await self._fetch_forecast(req)

    async def _fetch_forecast(self, req: WeatherRequest) -> ToolResult:
        # ── Geocode ───────────────────────────────────────────────────────────
        try:
            lat, lng = await geocode_city(req.city)
        except GeocodingError as exc:
            return ToolResult.failure(str(exc), self.source_name)

        # ── Fetch forecast ────────────────────────────────────────────────────
        cache_key = f"weather:{req.city.lower()}:{req.days}"

        params = {
            "latitude":  lat,
            "longitude": lng,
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
            "timezone": "auto",
            "forecast_days": req.days,
        }

        raw, cached = await self._cached_get(
            self.BASE_URL,
            params=params,
            cache_key=cache_key,
            ttl=self.default_ttl,
        )

        forecast = self._parse(req.city, lat, lng, raw, req.days)
        return ToolResult.success(
            data=forecast,
            source=self.source_name,
            cached=cached,
        )

    def _parse(
        self,
        city: str,
        lat: float,
        lng: float,
        raw: dict,
        num_days: int,
    ) -> WeatherForecast:
        d = raw.get("daily", {})
        tz = raw.get("timezone", "UTC")

        days: list[DayForecast] = []
        dates          = d.get("time", [])
        temps_max      = d.get("temperature_2m_max", [])
        temps_min      = d.get("temperature_2m_min", [])
        weather_codes  = d.get("weathercode", [])
        precip         = d.get("precipitation_sum", [])
        precip_prob    = d.get("precipitation_probability_max", [])
        wind           = d.get("windspeed_10m_max", [])
        uv             = d.get("uv_index_max", [])
        sunrises       = d.get("sunrise", [])
        sunsets        = d.get("sunset", [])

        for i in range(min(num_days, len(dates))):
            dt = datetime.strptime(dates[i], "%Y-%m-%d")
            code     = int(weather_codes[i]) if i < len(weather_codes) else 0
            t_max    = round(float(temps_max[i]), 1) if i < len(temps_max) else 0.0
            t_min    = round(float(temps_min[i]), 1) if i < len(temps_min) else 0.0
            pr       = round(float(precip[i]), 1) if i < len(precip) else 0.0
            pr_prob  = int(precip_prob[i]) if i < len(precip_prob) else 0
            ws       = round(float(wind[i]), 1) if i < len(wind) else 0.0
            uv_val   = round(float(uv[i]), 1) if i < len(uv) else 0.0

            # Parse sunrise/sunset to HH:MM
            def _hhmm(s):
                try:
                    return datetime.fromisoformat(s).strftime("%H:%M")
                except Exception:
                    return s

            days.append(DayForecast(
                date=dates[i],
                day_of_week=dt.strftime("%A"),
                temp_max_c=t_max,
                temp_min_c=t_min,
                temp_max_f=round(t_max * 9/5 + 32, 1),
                temp_min_f=round(t_min * 9/5 + 32, 1),
                condition=_wmo_label(code),
                emoji=_wmo_emoji(code),
                precipitation_mm=pr,
                precipitation_probability=pr_prob,
                wind_speed_kmh=ws,
                uv_index=uv_val,
                sunrise=_hhmm(sunrises[i]) if i < len(sunrises) else "N/A",
                sunset=_hhmm(sunsets[i]) if i < len(sunsets) else "N/A",
                travel_advice=_travel_advice(code, uv_val, ws),
            ))

        return WeatherForecast(
            city=city,
            country=None,
            latitude=lat,
            longitude=lng,
            timezone=tz,
            days=days,
            generated_at=datetime.now(timezone.utc).isoformat(),
        )
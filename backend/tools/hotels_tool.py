"""
backend/tools/hotels_tool.py
─────────────────────────────
Hotels and lodging via Hotellook / Travelpayouts.
  • Free Travelpayouts token (https://www.travelpayouts.com)
  • Resolves a destination through Hotellook lookup, then reads cached prices
  • Normalises lodging data into the planner accommodation schema
  • Cached 1 hour
  • Graceful estimated fallback when token/API is unavailable

API docs: https://support.travelpayouts.com/hc/en-us/categories/360002393672-API-and-data
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from backend.config import get_settings
from backend.tools.base import BaseTravelTool, ToolResult

HOTELLOOK_ENGINE_URL = "https://engine.hotellook.com/api/v2"
ESTIMATED_SOURCE = "estimated (add TRAVELPAYOUTS_TOKEN for live hotels)"

_VALID_TIERS = {"budget", "mid", "luxury"}
_TOKEN_PLACEHOLDERS = {
    "your_travelpayouts_token_here",
    "your_token_here",
    "travelpayouts_token",
}


# ── Pydantic models ───────────────────────────────────────────────────────────

class HotelsRequest(BaseModel):
    city: str = Field(..., min_length=1, max_length=100)
    check_in: date
    check_out: date
    limit: int = Field(default=8, ge=1, le=50)
    max_price_usd: int | None = Field(default=None, gt=0)
    tier: str = "mid"

    @field_validator("tier", mode="before")
    @classmethod
    def normalise_tier(cls, v):
        tier = str(v or "mid").lower().strip()
        return tier if tier in _VALID_TIERS else "mid"

    @model_validator(mode="after")
    def ensure_valid_dates(self):
        if self.check_out <= self.check_in:
            self.check_out = self.check_in + timedelta(days=1)
        return self


@dataclass
class Hotel:
    name: str
    area: str
    price_per_night_usd: float
    stars: float
    rating: float
    lat: float
    lng: float
    hotel_id: str


@dataclass
class HotelsResult:
    city: str
    check_in: str
    check_out: str
    total_found: int
    hotels: list[Hotel]
    generated_at: str


# ── Tool ──────────────────────────────────────────────────────────────────────

class HotelsTool(BaseTravelTool):
    tool_name = "hotels"
    source_name = "Hotellook"
    default_ttl = 3600

    async def run(self, **kwargs) -> ToolResult:
        req = HotelsRequest(**kwargs)
        return await self._fetch_hotels(req)

    async def _fetch_hotels(self, req: HotelsRequest) -> ToolResult:
        settings = get_settings()

        token = (settings.travelpayouts_token or "").strip()
        if not token or token.lower() in _TOKEN_PLACEHOLDERS:
            self._log.warning("travelpayouts_token_missing", hint="Set TRAVELPAYOUTS_TOKEN in .env")
            return self._estimated_fallback(req)

        marker = (settings.travelpayouts_marker or "").strip()
        engine_url = self._engine_url(settings.travelpayouts_url)

        try:
            location, lookup_cached = await self._lookup_location(req, engine_url, token, marker)
            raw, prices_cached = await self._fetch_prices(req, engine_url, token, marker, location)
            raw_hotels = self._extract_hotels(raw)
            hotels = self._parse(raw_hotels, req)

            if raw_hotels and not hotels:
                raise ValueError("Hotellook returned hotels, but none could be parsed")

            return ToolResult.success(
                data=HotelsResult(
                    city=req.city,
                    check_in=req.check_in.isoformat(),
                    check_out=req.check_out.isoformat(),
                    total_found=len(hotels),
                    hotels=hotels,
                    generated_at=datetime.now(timezone.utc).isoformat(),
                ),
                source=self.source_name,
                cached=lookup_cached and prices_cached,
            )
        except Exception as exc:
            self._log.warning("hotellook_api_error", error=str(exc))
            return self._estimated_fallback(req)

    async def _lookup_location(
        self,
        req: HotelsRequest,
        engine_url: str,
        token: str,
        marker: str,
    ) -> tuple[str, bool]:
        params: dict[str, Any] = {
            "query": req.city,
            "lang": "en",
            "lookFor": "city",
            "limit": 1,
            "token": token,
        }
        if marker:
            params["marker"] = marker

        raw, cached = await self._cached_get(
            f"{engine_url}/lookup.json",
            params=params,
            cache_key=f"hotels:lookup:{req.city.lower().strip()}",
            ttl=self.default_ttl,
        )
        return self._location_from_lookup(raw, req.city), cached

    async def _fetch_prices(
        self,
        req: HotelsRequest,
        engine_url: str,
        token: str,
        marker: str,
        location: str,
    ) -> tuple[Any, bool]:
        params: dict[str, Any] = {
            "location": location,
            "checkIn": req.check_in.isoformat(),
            "checkOut": req.check_out.isoformat(),
            "currency": "usd",
            "limit": min(max(req.limit * 3, req.limit), 50),
            "token": token,
        }
        if marker:
            params["marker"] = marker

        cache_key = (
            f"hotels:prices:{location.lower()}:{req.check_in}:{req.check_out}:"
            f"{req.limit}:{req.max_price_usd or 'any'}:{req.tier}"
        )
        return await self._cached_get(
            f"{engine_url}/cache.json",
            params=params,
            cache_key=cache_key,
            ttl=self.default_ttl,
        )

    def _parse(self, raw_hotels: list[Any], req: HotelsRequest) -> list[Hotel]:
        hotels: list[Hotel] = []

        for item in raw_hotels:
            if not isinstance(item, dict):
                continue

            try:
                price = self._first_number(
                    item.get("priceFrom"),
                    item.get("priceAvg"),
                    item.get("price"),
                    item.get("price_per_night"),
                    item.get("pricePerNight"),
                )
                if price is None:
                    continue
                if req.max_price_usd is not None and price > req.max_price_usd:
                    continue

                location = item.get("location") if isinstance(item.get("location"), dict) else {}
                geo = location.get("geo") if isinstance(location.get("geo"), dict) else {}

                hotels.append(Hotel(
                    name=str(item.get("hotelName") or item.get("name") or f"{req.city} Hotel"),
                    area=str(
                        location.get("name")
                        or item.get("locationName")
                        or item.get("district")
                        or item.get("address")
                        or f"Central {req.city}"
                    ),
                    price_per_night_usd=round(price, 2),
                    stars=self._first_number(item.get("stars"), item.get("starRating"), default=0.0) or 0.0,
                    rating=self._first_number(item.get("rating"), item.get("score"), default=0.0) or 0.0,
                    lat=self._first_number(geo.get("lat"), location.get("lat"), item.get("lat"), default=0.0) or 0.0,
                    lng=self._first_number(
                        geo.get("lon"),
                        geo.get("lng"),
                        location.get("lon"),
                        location.get("lng"),
                        item.get("lon"),
                        item.get("lng"),
                        default=0.0,
                    ) or 0.0,
                    hotel_id=str(item.get("hotelId") or item.get("id") or item.get("hotel_id") or ""),
                ))
            except Exception as exc:
                self._log.warning("hotel_parse_error", error=str(exc))
                continue

        hotels.sort(key=lambda hotel: hotel.price_per_night_usd)
        return hotels[: req.limit]

    def _estimated_fallback(self, req: HotelsRequest) -> ToolResult:
        hotels = self._estimated_hotels(req)
        return ToolResult.success(
            data=HotelsResult(
                city=req.city,
                check_in=req.check_in.isoformat(),
                check_out=req.check_out.isoformat(),
                total_found=len(hotels),
                hotels=hotels,
                generated_at=datetime.now(timezone.utc).isoformat(),
            ),
            source=ESTIMATED_SOURCE,
            cached=False,
        )

    def _estimated_hotels(self, req: HotelsRequest) -> list[Hotel]:
        tier_profiles = {
            "budget": {"base": 55.0, "stars": 2.0, "rating": 7.7, "names": ["Budget Hotel", "City Inn", "Guesthouse"]},
            "mid": {"base": 125.0, "stars": 3.5, "rating": 8.4, "names": ["Central Hotel", "Boutique Stay", "Garden Hotel"]},
            "luxury": {"base": 320.0, "stars": 5.0, "rating": 9.1, "names": ["Grand Hotel", "Palace Hotel", "Luxury Suites"]},
        }
        profile = tier_profiles.get(req.tier, tier_profiles["mid"])
        base_price = float(req.max_price_usd) * 0.75 if req.max_price_usd else float(profile["base"])
        multipliers = [0.85, 1.0, 1.15]

        hotels: list[Hotel] = []
        for index, multiplier in enumerate(multipliers):
            price = round(max(1.0, base_price * multiplier), 2)
            if req.max_price_usd is not None:
                price = min(price, float(req.max_price_usd))

            names = profile["names"]
            hotels.append(Hotel(
                name=f"{req.city} {names[index]}",
                area=["City Centre", "Downtown", "Near Transit"][index],
                price_per_night_usd=price,
                stars=float(profile["stars"]),
                rating=round(float(profile["rating"]) + (index * 0.1), 1),
                lat=0.0,
                lng=0.0,
                hotel_id=f"estimated_{req.city.lower().replace(' ', '_')}_{index + 1}",
            ))

        hotels.sort(key=lambda hotel: hotel.price_per_night_usd)
        return hotels[: req.limit]

    @staticmethod
    def _engine_url(configured_url: str) -> str:
        configured = (configured_url or "").rstrip("/")
        if configured and "api.travelpayouts.com" not in configured:
            return configured
        return HOTELLOOK_ENGINE_URL

    @staticmethod
    def _location_from_lookup(raw: Any, fallback: str) -> str:
        if not isinstance(raw, dict):
            return fallback

        candidates: list[Any] = []
        results = raw.get("results")
        if isinstance(results, dict):
            locations = results.get("locations")
            if isinstance(locations, list):
                candidates.extend(locations)
        elif isinstance(results, list):
            candidates.extend(results)

        locations = raw.get("locations")
        if isinstance(locations, list):
            candidates.extend(locations)

        for item in candidates:
            if not isinstance(item, dict):
                continue
            value = (
                item.get("name")
                or item.get("cityName")
                or item.get("label")
                or item.get("fullName")
            )
            if value:
                return str(value)

        return fallback

    @staticmethod
    def _extract_hotels(raw: Any) -> list[Any]:
        if isinstance(raw, list):
            return raw
        if not isinstance(raw, dict):
            return []

        for key in ("hotels", "results", "data"):
            value = raw.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict) and isinstance(value.get("hotels"), list):
                return value["hotels"]

        return []

    @staticmethod
    def _first_number(*values: Any, default: float | None = None) -> float | None:
        for value in values:
            if value is None or value == "":
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
        return default

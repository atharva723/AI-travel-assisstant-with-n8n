"""
backend/tools/restaurants_tool.py
──────────────────────────────────
Restaurants via Geoapify Places API.
  • Geoapify Places is OpenStreetMap-based (https://www.geoapify.com/places-api)
  • Search by city + optional cuisine, dietary tags, and price level
  • Normalises restaurant data into a consistent schema
  • Cached 2 hours (restaurant listings change but not minute-to-minute)
  • Graceful estimated fallback when API key is not configured or requests fail

API docs: https://apidocs.geoapify.com/docs/places/
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field, field_validator

from backend.tools.base import BaseTravelTool, ToolResult, geocode_city

GEOAPIFY_PLACES_URL = "https://api.geoapify.com/v2/places"
RESTAURANT_CATEGORY = "catering.restaurant"
DEFAULT_RADIUS_M = 10_000

_PRICE_ESTIMATES_USD: dict[int, float] = {
    0: 25.0,
    1: 10.0,
    2: 25.0,
    3: 50.0,
    4: 90.0,
}

_DIETARY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "vegetarian": ("vegetarian", "veggie", "plant-based", "plant based"),
    "vegan": ("vegan", "plant-based", "plant based"),
    "halal": ("halal",),
    "kosher": ("kosher",),
    "gluten-free": ("gluten", "gluten-free", "gluten_free", "gluten free", "celiac", "coeliac"),
}

_DIETARY_CONDITIONS: dict[str, str] = {
    "vegetarian": "vegetarian",
    "vegan": "vegan",
    "halal": "halal",
    "kosher": "kosher",
    "gluten-free": "gluten_free",
}

_DIETARY_CATEGORY_SUFFIXES: dict[str, str] = {
    "vegetarian": "vegetarian",
    "vegan": "vegan",
    "halal": "halal",
    "kosher": "kosher",
    "gluten-free": "gluten_free",
}


# ── Pydantic models ───────────────────────────────────────────────────────────

class RestaurantsRequest(BaseModel):
    city: str = Field(..., min_length=1, max_length=100)
    limit: int = Field(default=12, ge=1, le=50)
    cuisine: str | None = None
    dietary: list[str] = Field(default_factory=list)
    price_level: int | None = Field(default=None, ge=1, le=4)

    @field_validator("city", mode="before")
    @classmethod
    def strip_city(cls, v: str) -> str:
        return v.strip()

    @field_validator("cuisine", mode="before")
    @classmethod
    def clean_cuisine(cls, v: str | None) -> str | None:
        cleaned = v.strip().lower() if v else None
        return cleaned or None

    @field_validator("dietary", mode="before")
    @classmethod
    def clean_dietary(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            v = [v]
        cleaned: set[str] = set()
        for item in v:
            value = str(item).strip().lower().replace("_", "-")
            if not value:
                continue
            if value in {"gluten", "gluten free"}:
                value = "gluten-free"
            cleaned.add(value)
        return sorted(cleaned)


@dataclass
class Restaurant:
    name: str
    cuisine: str
    area: str
    lat: float
    lng: float
    price_level: int
    est_cost_usd: float
    rating: float
    dietary_tags: list[str] = field(default_factory=list)
    fsq_id: str = ""


@dataclass
class RestaurantsResult:
    city: str
    total_found: int
    restaurants: list[Restaurant]
    generated_at: str


# ── Tool ──────────────────────────────────────────────────────────────────────

class RestaurantsTool(BaseTravelTool):
    tool_name = "restaurants"
    source_name = "Geoapify"
    default_ttl = 7200

    async def run(self, **kwargs) -> ToolResult:
        req = RestaurantsRequest(**kwargs)
        return await self._fetch_restaurants(req)

    async def _fetch_restaurants(self, req: RestaurantsRequest) -> ToolResult:
        from backend.config import get_settings
        settings = get_settings()

        api_key = str(getattr(settings, "geoapify_api_key", "") or "").strip()
        if not api_key or api_key == "your_geoapify_key_here":
            self._log.warning("geoapify_key_missing", hint="Set GEOAPIFY_API_KEY in .env")
            return self._estimated_fallback(req)

        try:
            lat, lng = await geocode_city(req.city)
        except Exception as exc:
            self._log.warning("geoapify_geocode_error", error=str(exc))
            return self._estimated_fallback(req)

        params: dict[str, Any] = {
            "categories": ",".join(self._request_categories(req.dietary)),
            "filter": f"circle:{lng},{lat},{DEFAULT_RADIUS_M}",
            "bias": f"proximity:{lng},{lat}",
            "limit": min(req.limit, 50),
            "apiKey": api_key,
        }
        conditions = self._dietary_conditions(req.dietary)
        if conditions:
            params["conditions"] = ",".join(conditions)

        cache_key = (
            f"restaurants:{req.city.lower()}:{req.cuisine or 'restaurant'}:"
            f"{','.join(req.dietary) or 'all'}:{req.price_level or 'all'}:{req.limit}"
        )

        try:
            data, cached = await self._cached_get(
                GEOAPIFY_PLACES_URL,
                params=params,
                cache_key=cache_key,
                ttl=self.default_ttl,
            )
        except Exception as exc:
            self._log.warning("geoapify_api_error", error=str(exc))
            return self._estimated_fallback(req)

        restaurants = self._parse(data, req, lat, lng)
        return ToolResult.success(
            data=RestaurantsResult(
                city=req.city,
                total_found=len(restaurants),
                restaurants=restaurants[: req.limit],
                generated_at=datetime.now(timezone.utc).isoformat(),
            ),
            source=self.source_name,
            cached=cached,
        )

    def _parse(self, raw: dict, req: RestaurantsRequest, city_lat: float, city_lng: float) -> list[Restaurant]:
        restaurants: list[Restaurant] = []

        for feature in raw.get("features", []):
            try:
                properties = feature.get("properties", {}) or {}
                categories = self._category_names(properties.get("categories", []))
                cuisine = self._cuisine_from_categories(categories, req.cuisine)
                price_level = self._price_level(
                    properties.get("price_level") or properties.get("price")
                )
                estimate_level = req.price_level or price_level or 2
                name = properties.get("name") or "Unnamed Restaurant"
                lat, lng = self._coordinates(feature, properties, city_lat, city_lng)

                restaurants.append(Restaurant(
                    name=name,
                    cuisine=cuisine,
                    area=self._area_from_properties(properties, req.city),
                    lat=lat,
                    lng=lng,
                    price_level=price_level,
                    est_cost_usd=_PRICE_ESTIMATES_USD.get(estimate_level, 25.0),
                    rating=self._safe_float(properties.get("rating"), 0.0),
                    dietary_tags=self._dietary_tags(categories),
                    fsq_id=properties.get("place_id", ""),
                ))
            except Exception as exc:
                self._log.warning("restaurant_parse_error", error=str(exc))
                continue

        if req.dietary:
            matches = [
                restaurant
                for restaurant in restaurants
                if any(tag in restaurant.dietary_tags for tag in req.dietary)
            ]
            if matches:
                return matches

        return restaurants

    def _estimated_fallback(self, req: RestaurantsRequest) -> ToolResult:
        cuisine = (req.cuisine or "local").title()
        requested_tags = list(req.dietary)
        price_level = req.price_level or 2
        restaurants = [
            Restaurant(
                name=f"Popular {cuisine} Restaurant",
                cuisine=cuisine,
                area=f"Central {req.city}",
                lat=0.0,
                lng=0.0,
                price_level=price_level,
                est_cost_usd=_PRICE_ESTIMATES_USD.get(price_level, 25.0),
                rating=0.0,
                dietary_tags=requested_tags,
                fsq_id="",
            ),
            Restaurant(
                name=f"{req.city} Neighborhood Bistro",
                cuisine="Local",
                area=req.city,
                lat=0.0,
                lng=0.0,
                price_level=min(price_level + 1, 4),
                est_cost_usd=_PRICE_ESTIMATES_USD.get(min(price_level + 1, 4), 25.0),
                rating=0.0,
                dietary_tags=requested_tags,
                fsq_id="",
            ),
        ][: min(req.limit, 2)]

        return ToolResult.success(
            data=RestaurantsResult(
                city=req.city,
                total_found=len(restaurants),
                restaurants=restaurants,
                generated_at=datetime.now(timezone.utc).isoformat(),
            ),
            source="estimated (add GEOAPIFY_API_KEY for live restaurants)",
            cached=False,
        )

    @staticmethod
    def _request_categories(dietary: list[str]) -> list[str]:
        categories = [RESTAURANT_CATEGORY]
        categories.extend(
            f"{RESTAURANT_CATEGORY}.{_DIETARY_CATEGORY_SUFFIXES[tag]}"
            for tag in dietary
            if tag in _DIETARY_CATEGORY_SUFFIXES
        )
        return categories

    @staticmethod
    def _category_names(categories: Any) -> list[str]:
        if isinstance(categories, list):
            return [str(category) for category in categories if str(category).strip()]
        if isinstance(categories, str):
            return [category]
        return []

    @staticmethod
    def _cuisine_from_categories(categories: list[str], fallback: str | None) -> str:
        if fallback:
            return fallback.title()

        for category in categories:
            parts = category.split(".")
            if len(parts) > 2 and parts[0] == "catering" and parts[1] == "restaurant":
                cuisine = parts[-1].replace("_", " ").replace("-", " ")
                if cuisine not in {"restaurant", "vegan", "vegetarian", "halal", "kosher", "gluten free"}:
                    return cuisine.title()
        return (fallback or "Restaurant").title()

    @staticmethod
    def _area_from_properties(properties: dict, city: str) -> str:
        for key in ("address_line2", "district", "suburb", "city"):
            value = properties.get(key)
            if value:
                return str(value)
        return city

    @staticmethod
    def _coordinates(
        feature: dict,
        properties: dict,
        city_lat: float,
        city_lng: float,
    ) -> tuple[float, float]:
        lat = RestaurantsTool._safe_float(properties.get("lat"), city_lat)
        lng = RestaurantsTool._safe_float(properties.get("lon"), city_lng)

        geometry = feature.get("geometry", {}) or {}
        coordinates = geometry.get("coordinates")
        if isinstance(coordinates, list) and len(coordinates) >= 2:
            lng = RestaurantsTool._safe_float(coordinates[0], lng)
            lat = RestaurantsTool._safe_float(coordinates[1], lat)

        return lat, lng

    @staticmethod
    def _price_level(value: Any) -> int:
        try:
            price = int(value)
        except (TypeError, ValueError):
            return 0
        return price if 1 <= price <= 4 else 0

    @staticmethod
    def _safe_float(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _dietary_conditions(dietary: list[str]) -> list[str]:
        return [
            _DIETARY_CONDITIONS[tag]
            for tag in dietary
            if tag in _DIETARY_CONDITIONS
        ]

    @staticmethod
    def _dietary_tags(categories: list[str]) -> list[str]:
        haystack = " ".join(categories).lower()
        return [
            tag
            for tag, keywords in _DIETARY_KEYWORDS.items()
            if any(keyword in haystack for keyword in keywords)
        ]

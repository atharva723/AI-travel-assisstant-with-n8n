"""
backend/tools/places_tool.py
────────────────────────────
Attractions and places via OpenTripMap API.
  • Free developer key (https://opentripmap.io/product)
  • Search by city + optional traveller interests
  • Enriches top results with descriptions when available
  • Cached 24 hours
  • Graceful estimated fallback when API key is not configured

API docs: https://opentripmap.io/docs
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field, field_validator

from backend.tools.base import BaseTravelTool, ToolResult, geocode_city


FALLBACK_SOURCE = "estimated (add OPENTRIPMAP_API_KEY for live places)"

_DEFAULT_KINDS = "interesting_places,cultural,historic,architecture,museums,natural,amusements"

_INTEREST_KINDS: dict[str, list[str]] = {
    "culture": ["cultural", "historic", "architecture", "museums", "religion"],
    "history": ["historic", "architecture", "museums", "monuments_and_memorials"],
    "art": ["museums", "cultural", "urban_environment"],
    "food": ["foods"],
    "nature": ["natural", "beaches", "gardens_and_parks", "national_parks"],
    "parks": ["gardens_and_parks", "natural", "national_parks"],
    "adventure": ["sport", "amusements", "natural"],
    "shopping": ["shops", "marketplaces"],
    "family": ["amusements", "zoos", "aquariums", "gardens_and_parks"],
}


# ── Pydantic models ───────────────────────────────────────────────────────────

class PlacesRequest(BaseModel):
    city: str = Field(..., min_length=1, max_length=100)
    limit: int = Field(default=12, ge=1, le=50)
    interests: list[str] = Field(default_factory=list)

    @field_validator("city")
    @classmethod
    def strip_city(cls, v: str) -> str:
        return v.strip()

    @field_validator("interests", mode="before")
    @classmethod
    def list_interests(cls, v):
        if v is None:
            return []
        if isinstance(v, str):
            return [v]
        return v

    @field_validator("interests")
    @classmethod
    def normalize_interests(cls, v: list[str]) -> list[str]:
        return [item.strip().lower() for item in v if item and item.strip()]


@dataclass
class Attraction:
    name: str
    category: str
    area: str
    lat: float
    lng: float
    description: str
    est_cost_usd: float
    duration_hours: float
    xid: str


@dataclass
class PlacesResult:
    city: str
    total_found: int
    places: list[Attraction]
    generated_at: str


# ── Tool ──────────────────────────────────────────────────────────────────────

class PlacesTool(BaseTravelTool):
    tool_name   = "places"
    source_name = "OpenTripMap"
    default_ttl = 86400

    async def run(self, **kwargs) -> ToolResult:
        try:
            req = PlacesRequest(**kwargs)
            return await self._fetch_places(req)
        except Exception as exc:
            city = str(kwargs.get("city", "")).strip() or "Unknown"
            self._log.warning("places_tool_fallback", error=str(exc))
            return self._fallback(city)

    async def _fetch_places(self, req: PlacesRequest) -> ToolResult:
        from backend.config import get_settings
        settings = get_settings()

        api_key = getattr(settings, "opentripmap_api_key", "").strip()
        if not api_key or api_key == "your_opentripmap_key_here":
            self._log.warning("opentripmap_key_missing", hint="Set OPENTRIPMAP_API_KEY in .env")
            return self._fallback(req.city)

        try:
            lat, lng = await geocode_city(req.city)
        except Exception as exc:
            self._log.warning("places_geocode_error", error=str(exc))
            return self._fallback(req.city)

        base_url = getattr(
            settings,
            "opentripmap_url",
            "https://api.opentripmap.com/0.1/en",
        ).rstrip("/")

        params = {
            "radius": 15000,
            "lon": lng,
            "lat": lat,
            "kinds": _kinds_for_interests(req.interests),
            "rate": 2,
            "format": "json",
            "limit": req.limit,
            "apikey": api_key,
        }
        cache_key = f"places:{req.city.lower()}:{req.limit}:{','.join(req.interests) or 'all'}"

        try:
            raw, cached = await self._cached_get(
                f"{base_url}/places/radius",
                params=params,
                cache_key=cache_key,
                ttl=self.default_ttl,
            )
        except Exception as exc:
            self._log.warning("opentripmap_radius_error", error=str(exc))
            return self._fallback(req.city, lat=lat, lng=lng)

        places: list[Attraction] = []
        radius_items = _radius_items(raw)
        named_items = [item for item in radius_items if str(item.get("name", "")).strip()]

        for item in named_items:
            detail: dict[str, Any] = {}
            xid = str(item.get("xid", "")).strip()
            if xid and len(places) < min(req.limit, 5):
                try:
                    detail, _ = await self._cached_get(
                        f"{base_url}/places/xid/{xid}",
                        params={"apikey": api_key},
                        cache_key=f"places:xid:{xid}",
                        ttl=self.default_ttl,
                    )
                except Exception as exc:
                    self._log.warning("opentripmap_xid_error", xid=xid, error=str(exc))

            try:
                places.append(_to_attraction(item, detail, req.city))
            except Exception as exc:
                self._log.warning("place_parse_error", error=str(exc))
                continue

            if len(places) >= req.limit:
                break

        return ToolResult.success(
            data=PlacesResult(
                city=req.city,
                total_found=len(named_items),
                places=places,
                generated_at=datetime.now(timezone.utc).isoformat(),
            ),
            source=self.source_name,
            cached=cached,
        )

    def _fallback(self, city: str, lat: float = 0.0, lng: float = 0.0) -> ToolResult:
        places = [
            Attraction(
                name=f"{city} Historic Centre",
                category="attraction",
                area=f"Central {city}",
                lat=lat,
                lng=lng,
                description=f"Estimated sightseeing area for first-time visitors to {city}.",
                est_cost_usd=0.0,
                duration_hours=1.5,
                xid="estimated_historic_centre",
            ),
            Attraction(
                name=f"{city} City Museum",
                category="museum",
                area=f"Central {city}",
                lat=lat,
                lng=lng,
                description=f"Estimated museum stop; add an OpenTripMap key for live place details in {city}.",
                est_cost_usd=0.0,
                duration_hours=2.0,
                xid="estimated_city_museum",
            ),
            Attraction(
                name=f"{city} Public Park",
                category="park",
                area=f"Central {city}",
                lat=lat,
                lng=lng,
                description=f"Estimated outdoor break near the main visitor areas of {city}.",
                est_cost_usd=0.0,
                duration_hours=1.0,
                xid="estimated_public_park",
            ),
        ]
        return ToolResult.success(
            data=PlacesResult(
                city=city,
                total_found=len(places),
                places=places,
                generated_at=datetime.now(timezone.utc).isoformat(),
            ),
            source=FALLBACK_SOURCE,
            cached=False,
        )


def _kinds_for_interests(interests: list[str]) -> str:
    if not interests:
        return _DEFAULT_KINDS

    kinds: list[str] = []
    for interest in interests:
        kinds.extend(_INTEREST_KINDS.get(interest, [interest]))

    seen: set[str] = set()
    return ",".join(kind for kind in kinds if not (kind in seen or seen.add(kind)))


def _radius_items(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]

    if not isinstance(raw, dict):
        return []

    if isinstance(raw.get("features"), list):
        items: list[dict[str, Any]] = []
        for feature in raw["features"]:
            props = feature.get("properties", {}) if isinstance(feature, dict) else {}
            geometry = feature.get("geometry", {}) if isinstance(feature, dict) else {}
            item = dict(props)
            if isinstance(geometry, dict):
                coords = geometry.get("coordinates", [])
                if len(coords) >= 2:
                    item["point"] = {"lon": coords[0], "lat": coords[1]}
            items.append(item)
        return items

    for key in ("places", "results", "items"):
        if isinstance(raw.get(key), list):
            return [item for item in raw[key] if isinstance(item, dict)]

    return []


def _to_attraction(item: dict[str, Any], detail: dict[str, Any], city: str) -> Attraction:
    name = str(item.get("name") or detail.get("name") or "").strip()
    kinds = str(detail.get("kinds") or item.get("kinds") or "")
    category = _category_from_kinds(kinds)
    lat, lng = _coordinates(item, detail)

    return Attraction(
        name=name,
        category=category,
        area=_area(city, item.get("dist")),
        lat=lat,
        lng=lng,
        description=_description(detail, name, category, city),
        est_cost_usd=0.0,
        duration_hours=_duration_hours(category),
        xid=str(item.get("xid") or detail.get("xid") or ""),
    )


def _coordinates(item: dict[str, Any], detail: dict[str, Any]) -> tuple[float, float]:
    point = item.get("point") if isinstance(item.get("point"), dict) else detail.get("point", {})
    if not isinstance(point, dict):
        return 0.0, 0.0
    return _float(point.get("lat")), _float(point.get("lon"))


def _description(detail: dict[str, Any], name: str, category: str, city: str) -> str:
    wiki = detail.get("wikipedia_extracts", {})
    if isinstance(wiki, dict) and wiki.get("text"):
        return str(wiki["text"]).strip()

    info = detail.get("info", {})
    if isinstance(info, dict) and info.get("descr"):
        return str(info["descr"]).strip()

    return f"Popular {category} in {city}: {name}."


def _category_from_kinds(kinds: str) -> str:
    lowered = kinds.lower()
    if "museums" in lowered:
        return "museum"
    if any(token in lowered for token in ("gardens_and_parks", "national_parks", "natural", "beaches")):
        return "park"
    if any(token in lowered for token in ("foods", "restaurants")):
        return "food"
    if any(token in lowered for token in ("shops", "marketplaces")):
        return "shopping"
    if any(token in lowered for token in ("religion", "monuments_and_memorials", "historic")):
        return "landmark"
    if "architecture" in lowered:
        return "attraction"
    return "attraction"


def _area(city: str, dist: Any) -> str:
    distance_m = _float(dist)
    if distance_m <= 0:
        return city
    if distance_m < 1500:
        return f"Central {city}"
    return f"{round(distance_m / 1000, 1)} km from center"


def _duration_hours(category: str) -> float:
    return {
        "museum": 2.0,
        "park": 1.5,
        "food": 1.0,
        "shopping": 1.5,
        "landmark": 1.0,
        "attraction": 1.5,
    }.get(category, 1.5)


def _float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0

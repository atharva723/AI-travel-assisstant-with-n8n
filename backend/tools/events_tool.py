"""
backend/tools/events_tool.py
──────────────────────────────
Local events via Ticketmaster Discovery API v2.
  • Free developer account (https://developer.ticketmaster.com)
  • Search by city + date range + optional category filter
  • Normalises event data into a consistent schema
  • Cached 2 hours (event listings change but not minute-to-minute)
  • Graceful empty fallback when API key is not configured

API docs: https://developer.ticketmaster.com/products-and-docs/apis/discovery-api/v2/
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from backend.tools.base import BaseTravelTool, ToolResult

BASE_URL = "https://app.ticketmaster.com/discovery/v2/events.json"

# Ticketmaster segment IDs → our category labels
_SEGMENT_MAP: dict[str, str] = {
    "KZFzniwnSyZfZ7v7nJ": "music",
    "KZFzniwnSyZfZ7v7nE": "sports",
    "KZFzniwnSyZfZ7v7na": "arts & theatre",
    "KZFzniwnSyZfZ7v7nn": "film",
    "KZFzniwnSyZfZ7v7n1": "miscellaneous",
}

_CATEGORY_TO_SEGMENT: dict[str, str] = {v: k for k, v in _SEGMENT_MAP.items()}


# ── Pydantic models ───────────────────────────────────────────────────────────

class EventsRequest(BaseModel):
    city: str = Field(..., min_length=1, max_length=100)
    start_date: date = Field(default_factory=date.today)
    end_date: date | None = None
    category: str | None = None
    max_results: int = Field(default=10, ge=1, le=50)

    @field_validator("end_date", mode="before")
    @classmethod
    def default_end_date(cls, v, info):
        if v is None:
            start = info.data.get("start_date", date.today())
            return start + timedelta(days=7)
        return v

    @field_validator("category", mode="before")
    @classmethod
    def lower_cat(cls, v):
        return v.lower().strip() if v else v


@dataclass
class Event:
    event_id: str
    name: str
    date: str
    time: str
    venue: str
    venue_address: str
    city: str
    category: str
    genre: str
    price_min_usd: float | None
    price_max_usd: float | None
    price_display: str
    url: str
    image_url: str
    status: str          # "onsale" | "offsale" | "cancelled" | "rescheduled"
    coordinates: dict[str, float] | None


@dataclass
class EventsResult:
    city: str
    start_date: str
    end_date: str
    total_found: int
    events: list[Event]
    generated_at: str


# ── Tool ──────────────────────────────────────────────────────────────────────

class EventsTool(BaseTravelTool):
    tool_name   = "events"
    source_name = "Ticketmaster"
    default_ttl = 7200  # 2 hours

    async def run(self, **kwargs) -> ToolResult:
        req = EventsRequest(**kwargs)
        return await self._fetch_events(req)

    async def _fetch_events(self, req: EventsRequest) -> ToolResult:
        from backend.config import get_settings
        settings = get_settings()

        api_key = settings.ticketmaster_api_key
        if not api_key or api_key == "your_ticketmaster_key_here":
            self._log.warning("ticketmaster_key_missing", hint="Set TICKETMASTER_API_KEY in .env")
            return self._empty_fallback(req)

        end = req.end_date or (req.start_date + timedelta(days=7))
        start_dt = datetime.combine(req.start_date, datetime.min.time()).replace(tzinfo=timezone.utc)
        end_dt   = datetime.combine(end, datetime.max.time().replace(microsecond=0)).replace(tzinfo=timezone.utc)

        params: dict = {
            "apikey":       api_key,
            "city":         req.city,
            "startDateTime": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endDateTime":   end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "size":         min(req.max_results, 50),
            "sort":         "date,asc",
            "locale":       "*",
        }

        if req.category and req.category in _CATEGORY_TO_SEGMENT:
            params["segmentId"] = _CATEGORY_TO_SEGMENT[req.category]

        cache_key = (
            f"events:{req.city.lower()}:{req.start_date}:{end}:{req.category or 'all'}"
        )

        try:
            raw, cached = await self._cached_get(
                BASE_URL,
                params=params,
                cache_key=cache_key,
                ttl=self.default_ttl,
            )
        except Exception as exc:
            self._log.warning("ticketmaster_api_error", error=str(exc))
            return self._empty_fallback(req)

        events = self._parse(raw, req.city)
        total  = raw.get("page", {}).get("totalElements", len(events))

        return ToolResult.success(
            data=EventsResult(
                city=req.city,
                start_date=req.start_date.isoformat(),
                end_date=end.isoformat(),
                total_found=total,
                events=events[: req.max_results],
                generated_at=datetime.now(timezone.utc).isoformat(),
            ),
            source=self.source_name,
            cached=cached,
        )

    def _parse(self, raw: dict, city: str) -> list[Event]:
        embedded = raw.get("_embedded", {})
        raw_events = embedded.get("events", [])
        events: list[Event] = []

        for ev in raw_events:
            try:
                # Date / time
                dates   = ev.get("dates", {}).get("start", {})
                ev_date = dates.get("localDate", "TBD")
                ev_time = dates.get("localTime", "TBD")
                status  = ev.get("dates", {}).get("status", {}).get("code", "onsale")

                # Venue
                venues_emb = ev.get("_embedded", {}).get("venues", [{}])
                venue = venues_emb[0] if venues_emb else {}
                venue_name = venue.get("name", "TBD")
                venue_addr = ", ".join(filter(None, [
                    venue.get("address", {}).get("line1"),
                    venue.get("city", {}).get("name"),
                    venue.get("country", {}).get("name"),
                ]))
                coords_raw = venue.get("location", {})
                coords = (
                    {"lat": float(coords_raw["latitude"]), "lng": float(coords_raw["longitude"])}
                    if coords_raw.get("latitude")
                    else None
                )

                # Category / genre
                classifs = ev.get("classifications", [{}])
                seg_id   = classifs[0].get("segment", {}).get("id", "")
                category = _SEGMENT_MAP.get(seg_id, "event")
                genre    = classifs[0].get("genre", {}).get("name", "")

                # Price
                price_ranges = ev.get("priceRanges", [])
                if price_ranges:
                    p_min = price_ranges[0].get("min")
                    p_max = price_ranges[0].get("max")
                    price_display = (
                        f"${p_min:.0f}–${p_max:.0f}"
                        if p_min and p_max
                        else (f"From ${p_min:.0f}" if p_min else "Price TBA")
                    )
                else:
                    p_min, p_max = None, None
                    price_display = "Price TBA"

                # Image — prefer 16:9 aspect ratio
                images = ev.get("images", [])
                img = next(
                    (i["url"] for i in images if i.get("ratio") == "16_9"),
                    images[0]["url"] if images else "",
                )

                events.append(Event(
                    event_id=ev.get("id", ""),
                    name=ev.get("name", "Unnamed Event"),
                    date=ev_date,
                    time=ev_time,
                    venue=venue_name,
                    venue_address=venue_addr,
                    city=city,
                    category=category,
                    genre=genre,
                    price_min_usd=float(p_min) if p_min else None,
                    price_max_usd=float(p_max) if p_max else None,
                    price_display=price_display,
                    url=ev.get("url", ""),
                    image_url=img,
                    status=status,
                    coordinates=coords,
                ))
            except Exception as exc:
                self._log.warning("event_parse_error", error=str(exc))
                continue

        return events

    def _empty_fallback(self, req: EventsRequest) -> ToolResult:
        """Return an empty result when live Ticketmaster events are unavailable."""
        start = req.start_date
        return ToolResult.success(
            data=EventsResult(
                city=req.city,
                start_date=start.isoformat(),
                end_date=(req.end_date or start + timedelta(days=7)).isoformat(),
                total_found=0,
                events=[],
                generated_at=datetime.now(timezone.utc).isoformat(),
            ),
            source="unavailable (add TICKETMASTER_API_KEY for live events)",
            cached=False,
        )
"""
backend/routers/tools.py
GET  /tools/weather      — Open-Meteo (free, no key)
GET  /tools/currency     — Frankfurter ECB (free, no key)
GET  /tools/events       — Ticketmaster (free key)
GET  /tools/places       — OpenTripMap attractions (free key)
GET  /tools/restaurants  — Geoapify restaurants (free key)
GET  /tools/flights      — Travelpayouts/Aviasales prices (free token)
GET  /tools/hotels       — Hotellook prices (free token)
POST /tools/multi        — Parallel fan-out across multiple tools
"""

import asyncio
import dataclasses
from datetime import date, timedelta
from typing import Any, Literal

import structlog
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from backend.limiter import limiter
from backend.tools import (
    CurrencyTool,
    EventsTool,
    FlightsTool,
    HotelsTool,
    PlacesTool,
    RestaurantsTool,
    ToolResult,
    WeatherTool,
)

logger = structlog.get_logger(__name__)
router = APIRouter()


# ── Serialisation helper ──────────────────────────────────────────────────────

def _to_dict(obj: Any) -> Any:
    """Recursively convert dataclasses → dicts for JSON responses."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: _to_dict(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, list):
        return [_to_dict(i) for i in obj]
    if isinstance(obj, dict):
        return {k: _to_dict(v) for k, v in obj.items()}
    return obj


def _envelope(result: ToolResult) -> dict:
    return {
        "ok":         result.ok,
        "source":     result.source,
        "cached":     result.cached,
        "latency_ms": result.latency_ms,
        "data":       _to_dict(result.data) if result.ok else None,
        "error":      result.error,
    }


# ── Weather ───────────────────────────────────────────────────────────────────

@router.get("/weather")
@limiter.limit("60/minute")
async def get_weather(
    request: Request,
    city: str = Query(...),
    days: int = Query(default=7, ge=1, le=16),
) -> None:
    result = await WeatherTool().execute(city=city, days=days)
    return JSONResponse(_envelope(result))


# ── Currency ──────────────────────────────────────────────────────────────────

@router.get("/currency")
@limiter.limit("60/minute")
async def get_currency(
    request: Request,
    from_currency: str  = Query(default="USD"),
    to_currency:   str  = Query(default="JPY"),
    amount:        float = Query(default=1.0, gt=0),
) -> None:
    result = await CurrencyTool().execute(
        from_currency=from_currency,
        to_currency=to_currency,
        amount=amount,
    )
    return JSONResponse(_envelope(result))


# ── Events ────────────────────────────────────────────────────────────────────

@router.get("/events")
@limiter.limit("60/minute")
async def get_events(
    request:     Request,
    city:        str        = Query(...),
    start_date:  date       = Query(default_factory=date.today),
    end_date:    date | None = Query(default=None),
    category:    str | None  = Query(default=None),
    max_results: int        = Query(default=10, ge=1, le=50),
) -> None:
    result = await EventsTool().execute(
        city=city,
        start_date=start_date,
        end_date=end_date,
        category=category,
        max_results=max_results,
    )
    return JSONResponse(_envelope(result))


# ── Places (attractions) ──────────────────────────────────────────────────────

@router.get("/places")
@limiter.limit("60/minute")
async def get_places(
    request:   Request,
    city:      str  = Query(...),
    limit:     int  = Query(default=12, ge=1, le=30),
    interests: str | None = Query(default=None, description="Comma-separated: culture,food,nature"),
) -> None:
    interest_list = [i.strip() for i in interests.split(",")] if interests else []
    result = await PlacesTool().execute(city=city, limit=limit, interests=interest_list)
    return JSONResponse(_envelope(result))


# ── Restaurants ───────────────────────────────────────────────────────────────

@router.get("/restaurants")
@limiter.limit("60/minute")
async def get_restaurants(
    request:     Request,
    city:        str  = Query(...),
    limit:       int  = Query(default=12, ge=1, le=30),
    cuisine:     str | None = Query(default=None),
    dietary:     str | None = Query(default=None, description="Comma-separated: vegetarian,vegan,halal"),
    price_level: int | None = Query(default=None, ge=1, le=4),
) -> None:
    dietary_list = [d.strip() for d in dietary.split(",")] if dietary else []
    result = await RestaurantsTool().execute(
        city=city, limit=limit, cuisine=cuisine,
        dietary=dietary_list, price_level=price_level,
    )
    return JSONResponse(_envelope(result))


# ── Flights ───────────────────────────────────────────────────────────────────

@router.get("/flights")
@limiter.limit("30/minute")
async def get_flights(
    request:      Request,
    origin:       str  = Query(...),
    destination:  str  = Query(...),
    depart_date:  date = Query(default_factory=date.today),
    return_date:  date | None = Query(default=None),
    currency:     str  = Query(default="usd"),
) -> None:
    result = await FlightsTool().execute(
        origin=origin,
        destination=destination,
        depart_date=depart_date.isoformat(),
        return_date=return_date.isoformat() if return_date else None,
        currency=currency,
    )
    return JSONResponse(_envelope(result))


# ── Hotels ────────────────────────────────────────────────────────────────────

@router.get("/hotels")
@limiter.limit("60/minute")
async def get_hotels(
    request:       Request,
    city:          str  = Query(...),
    check_in:      date = Query(default_factory=date.today),
    check_out:     date | None = Query(default=None),
    limit:         int  = Query(default=8, ge=1, le=30),
    max_price_usd: int | None = Query(default=None, ge=0),
    tier:          str  = Query(default="mid"),
) -> None:
    _check_out = check_out or (check_in + timedelta(days=7))
    result = await HotelsTool().execute(
        city=city,
        check_in=check_in.isoformat(),
        check_out=_check_out.isoformat(),
        limit=limit,
        max_price_usd=max_price_usd,
        tier=tier,
    )
    return JSONResponse(_envelope(result))


# ── Multi-tool parallel fan-out ───────────────────────────────────────────────

class MultiToolRequest(BaseModel):
    city: str
    include: list[str] = ["weather", "events"]
    check_in:  date | None = None
    check_out: date | None = None


@router.post("/multi")
@limiter.limit("20/minute")
async def multi_tool(request: Request, body: MultiToolRequest) -> None:
    check_in  = body.check_in  or date.today()
    check_out = body.check_out or (check_in + timedelta(days=7))

    tasks = {}
    if "weather" in body.include:
        tasks["weather"] = WeatherTool().execute(city=body.city, days=7)
    if "events" in body.include:
        tasks["events"] = EventsTool().execute(
            city=body.city, start_date=check_in, end_date=check_out
        )

    results = await asyncio.gather(*tasks.values(), return_exceptions=True)
    output = {}
    for key, result in zip(tasks.keys(), results):
        if isinstance(result, Exception):
            output[key] = {"ok": False, "error": str(result)}
        else:
            output[key] = _to_dict(result.data) if result.ok else {"ok": False, "error": result.error}

    return JSONResponse({"city": body.city, "tools": output})
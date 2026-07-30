"""
backend/tools/flights_tool.py
─────────────────────────────
Flight prices via Travelpayouts / Aviasales Data API.
  • Free token (https://www.travelpayouts.com)
  • Uses cached cheapest prices for dates
  • Converts common city names to IATA city codes locally
  • Degrades gracefully when token/cities/API are unavailable
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator

from backend.tools.base import BaseTravelTool, ToolResult

UNAVAILABLE_SOURCE = "unavailable (add TRAVELPAYOUTS_TOKEN + resolvable cities for live flights)"
AVIASALES_HOST = "https://www.aviasales.com"

_CITY_TO_IATA: dict[str, str] = {
    "tokyo": "TYO",
    "paris": "PAR",
    "london": "LON",
    "new york": "NYC",
    "new york city": "NYC",
    "nyc": "NYC",
    "rome": "ROM",
    "barcelona": "BCN",
    "dubai": "DXB",
    "singapore": "SIN",
    "sydney": "SYD",
    "bangkok": "BKK",
    "mumbai": "BOM",
    "bombay": "BOM",
    "delhi": "DEL",
    "new delhi": "DEL",
    "san francisco": "SFO",
    "los angeles": "LAX",
    "la": "LAX",
    "chicago": "CHI",
    "miami": "MIA",
    "boston": "BOS",
    "washington dc": "WAS",
    "las vegas": "LAS",
    "toronto": "YTO",
    "vancouver": "YVR",
    "mexico city": "MEX",
    "amsterdam": "AMS",
    "berlin": "BER",
    "madrid": "MAD",
    "lisbon": "LIS",
    "vienna": "VIE",
    "prague": "PRG",
    "istanbul": "IST",
    "doha": "DOH",
    "abu dhabi": "AUH",
    "hong kong": "HKG",
    "seoul": "SEL",
    "beijing": "BJS",
    "shanghai": "SHA",
    "bengaluru": "BLR",
    "bangalore": "BLR",
    "hyderabad": "HYD",
    "chennai": "MAA",
    "kolkata": "CCU",
    "goa": "GOI",
    "rio de janeiro": "RIO",
    "sao paulo": "SAO",
    "cape town": "CPT",
    "johannesburg": "JNB",
    "auckland": "AKL",
}


class FlightsRequest(BaseModel):
    origin: str = Field(..., min_length=1, max_length=100)
    destination: str = Field(..., min_length=1, max_length=100)
    depart_date: date
    return_date: date | None = None
    currency: str = Field(default="usd", min_length=3, max_length=3)

    @field_validator("origin", "destination", mode="before")
    @classmethod
    def clean_city(cls, v: Any) -> str:
        return str(v).strip() if v is not None else ""

    @field_validator("currency", mode="before")
    @classmethod
    def lower_currency(cls, v: Any) -> str:
        return str(v or "usd").strip().lower()


@dataclass
class FlightOffer:
    price: float
    airline: str
    depart_date: str
    return_date: str | None
    transfers: int
    flight_number: str
    deep_link: str


@dataclass
class FlightsResult:
    origin: str
    destination: str
    origin_iata: str
    destination_iata: str
    currency: str
    cheapest_price: float
    offers: list[FlightOffer]
    note: str
    generated_at: str


class FlightsTool(BaseTravelTool):
    tool_name = "flights"
    source_name = "Travelpayouts"
    default_ttl = 3600

    async def run(self, **kwargs) -> ToolResult:
        try:
            req = FlightsRequest(**kwargs)
        except ValidationError as exc:
            return self._unavailable_result(
                origin=str(kwargs.get("origin", "")),
                destination=str(kwargs.get("destination", "")),
                currency=str(kwargs.get("currency", "usd")).lower(),
                note=f"Invalid flight search request: {exc.errors()[0]['msg']}",
            )

        from backend.config import get_settings

        settings = get_settings()
        token = (settings.travelpayouts_token or "").strip()
        if not token:
            return self._unavailable_result(
                req.origin,
                req.destination,
                req.currency,
                "Travelpayouts token is not configured; set TRAVELPAYOUTS_TOKEN for live flight prices.",
            )

        origin_iata = self._resolve_iata(req.origin)
        destination_iata = self._resolve_iata(req.destination)
        if not origin_iata or not destination_iata:
            return self._unavailable_result(
                req.origin,
                req.destination,
                req.currency,
                "Origin or destination could not be resolved to an IATA city code.",
                origin_iata=origin_iata or "",
                destination_iata=destination_iata or "",
            )

        base_url = (settings.travelpayouts_url or "https://api.travelpayouts.com").rstrip("/")
        url = f"{base_url}/aviasales/v3/prices_for_dates"
        params: dict[str, Any] = {
            "origin": origin_iata,
            "destination": destination_iata,
            "departure_at": req.depart_date.isoformat(),
            "currency": req.currency,
            "limit": 10,
            "sorting": "price",
            "one_way": "false" if req.return_date else "true",
        }
        if req.return_date:
            params["return_at"] = req.return_date.isoformat()

        cache_key = (
            f"flights:{origin_iata}:{destination_iata}:{req.depart_date.isoformat()}:"
            f"{req.return_date.isoformat() if req.return_date else 'oneway'}:{req.currency}"
        )

        try:
            raw, cached = await self._cached_get(
                url,
                params=params,
                headers={"X-Access-Token": token},
                cache_key=cache_key,
                ttl=self.default_ttl,
            )
        except Exception as exc:
            self._log.warning("travelpayouts_api_error", error=str(exc))
            return self._unavailable_result(
                req.origin,
                req.destination,
                req.currency,
                f"Travelpayouts flight request failed: {exc}",
                origin_iata=origin_iata,
                destination_iata=destination_iata,
            )

        offers = self._parse_offers(raw)
        cheapest = min((offer.price for offer in offers), default=0.0)
        note = "" if offers else "No cached Travelpayouts flight offers found for this route/date."

        return ToolResult.success(
            data=FlightsResult(
                origin=req.origin,
                destination=req.destination,
                origin_iata=origin_iata,
                destination_iata=destination_iata,
                currency=req.currency,
                cheapest_price=cheapest,
                offers=offers,
                note=note,
                generated_at=datetime.now(timezone.utc).isoformat(),
            ),
            source=self.source_name,
            cached=cached,
        )

    def _parse_offers(self, raw: dict[str, Any]) -> list[FlightOffer]:
        items = raw.get("data", []) if isinstance(raw, dict) else []
        if not isinstance(items, list):
            return []

        offers: list[FlightOffer] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                price = float(item.get("price") or 0)
                if price <= 0:
                    continue

                offers.append(
                    FlightOffer(
                        price=price,
                        airline=str(item.get("airline") or ""),
                        depart_date=str(item.get("departure_at") or ""),
                        return_date=(
                            str(item.get("return_at"))
                            if item.get("return_at") is not None
                            else None
                        ),
                        transfers=int(item.get("transfers") or 0),
                        flight_number=str(item.get("flight_number") or ""),
                        deep_link=self._normalise_link(item.get("link")),
                    )
                )
            except Exception as exc:
                self._log.warning("flight_offer_parse_error", error=str(exc))
                continue

        return offers

    @staticmethod
    def _normalise_link(link: Any) -> str:
        value = str(link or "").strip()
        if not value:
            return ""
        if value.startswith(("http://", "https://")):
            return value
        if not value.startswith("/"):
            value = f"/{value}"
        return f"{AVIASALES_HOST}{value}"

    @staticmethod
    def _resolve_iata(city: str) -> str | None:
        return _CITY_TO_IATA.get(city.lower().strip())

    def _unavailable_result(
        self,
        origin: str,
        destination: str,
        currency: str,
        note: str,
        origin_iata: str = "",
        destination_iata: str = "",
    ) -> ToolResult:
        return ToolResult.success(
            data=FlightsResult(
                origin=origin,
                destination=destination,
                origin_iata=origin_iata,
                destination_iata=destination_iata,
                currency=currency or "usd",
                cheapest_price=0.0,
                offers=[],
                note=note,
                generated_at=datetime.now(timezone.utc).isoformat(),
            ),
            source=UNAVAILABLE_SOURCE,
            cached=False,
        )

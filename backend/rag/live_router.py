"""
backend/rag/live_router.py
---------------------------
Deterministic live-data router for the chat concierge.

Given a free-text chat message, it:
  1. detects a destination (session entities first, then a geocoding-validated
     capitalized candidate — works for arbitrary cities), and
  2. detects intents by keyword (food / stays / flights / weather / events /
     attractions / scrape), then
  3. gathers live data by reusing the itinerary intel domain functions
     (`_places`, `_food`, ...), which already prefer n8n and fall back to the
     in-process tools — so chat shares the flights cache and graceful fallback.

The chat router grounds the LLM on the returned Markdown context. When any
selected tool was served by the offline fallback (n8n gateway down), the caller
shows a disclaimer.

No LLM tool-calling: the destination+intent detection is deterministic, which is
the reliable regime for a local model.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

import structlog

logger = structlog.get_logger(__name__)


# ── Intent keyword tables ──────────────────────────────────────────────────────

_INTENT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "food": ("food", "eat", "restaurant", "restaurants", "dining", "dine", "cuisine",
             "meal", "breakfast", "lunch", "dinner", "cafe", "coffee", "street food"),
    "stays": ("hotel", "hotels", "stay", "stays", "accommodation", "lodging",
              "hostel", "airbnb", "resort", "where to stay"),
    "flights": ("flight", "flights", "fly", "flying", "airfare", "airline", "airlines"),
    "weather": ("weather", "temperature", "rain", "raining", "climate", "forecast",
                "sunny", "cold", "hot", "what to pack", "what to wear"),
    "events": ("event", "events", "concert", "concerts", "festival", "festivals",
               "show", "shows", "gig", "happening", "nightlife"),
    "places": ("attraction", "attractions", "things to do", "see", "sightseeing",
               "sights", "visit", "places", "itinerary", "explore", "tourist",
               "landmark", "landmarks", "museum", "museums", "temple", "temples"),
    "scrape": ("tips", "hidden gem", "hidden gems", "local", "guide", "recommend",
               "recommendation", "recommendations", "off the beaten"),
}

# intent -> intel domain name (see backend/agents/intel._DOMAINS)
_INTENT_TO_DOMAIN: dict[str, str] = {
    "food": "food",
    "stays": "stays",
    "flights": "flights",
    "weather": "logistics",
    "events": "logistics",
    "places": "places",
    "scrape": "scrape",
}

# Friendly labels for the UI "using live tools" indicator.
_DOMAIN_LABEL: dict[str, str] = {
    "places": "attractions",
    "food": "restaurants",
    "stays": "hotels",
    "flights": "flights",
    "logistics": "weather & events",
    "scrape": "local web intel",
}

# When a destination is present but no explicit intent, gather a general overview.
_DEFAULT_DOMAINS: tuple[str, ...] = ("places", "food", "scrape")

# Words that look capitalized but are not destinations.
_STOPWORDS = {
    "I", "I'm", "Im", "The", "A", "An", "My", "We", "Is", "Are", "What", "When",
    "Where", "Which", "How", "Can", "Could", "Should", "Please", "Hi", "Hello",
    "Hey", "Give", "Tell", "Show", "Find", "Plan", "Best", "Good", "Top", "Some",
    "Any", "This", "That", "There", "Here", "Do", "Does", "Will", "Would",
}


@dataclass
class RouteDecision:
    destination: str | None
    intents: set[str] = field(default_factory=set)
    domains: list[str] = field(default_factory=list)

    @property
    def is_live(self) -> bool:
        return bool(self.destination and self.domains)


@dataclass
class LiveResult:
    context_md: str
    used_tools: list[str]          # friendly labels, for the UI indicator
    any_fallback: bool             # True if any selected tool used the offline fallback
    all_fallback: bool             # True if every selected tool used the offline fallback
    sources: dict[str, str]        # domain -> source ("n8n" / "n8n-cached" / "fallback" / ...)
    destination: str | None


# ── Detection ──────────────────────────────────────────────────────────────────

def _candidate_cities(message: str) -> list[str]:
    """Extract capitalized word-sequences that might be a city (longest first)."""
    # Prefer an explicit "to/in/for/visiting <City>" hint.
    hinted: list[str] = []
    for m in re.finditer(
        r"\b(?:to|in|for|at|visit|visiting|explore|around)\s+([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)*)",
        message,
    ):
        hinted.append(m.group(1).strip())

    # Any capitalized run of words.
    runs = re.findall(r"\b([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)*)", message)

    candidates: list[str] = []
    for c in hinted + runs:
        c = c.strip()
        if not c or c in _STOPWORDS:
            continue
        # Drop candidates that are entirely stopwords (e.g. "What Is").
        words = [w for w in c.split() if w not in _STOPWORDS]
        if not words:
            continue
        cleaned = " ".join(words)
        if cleaned not in candidates:
            candidates.append(cleaned)

    # Longest (most specific) first, capped to limit geocoding round-trips.
    candidates.sort(key=lambda s: len(s), reverse=True)
    return candidates[:4]


async def _resolve_destination(message: str, entities: dict | None) -> str | None:
    """Session entities first, then a geocoding-validated candidate from the text."""
    entities = entities or {}
    for key in ("destination", "current_city", "home_city"):
        val = entities.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    from backend.tools.base import geocode_city, GeocodingError

    for cand in _candidate_cities(message):
        try:
            await geocode_city(cand)
            return cand
        except GeocodingError:
            continue
        except Exception as exc:  # network/other — stop probing, be safe
            logger.info("destination_geocode_error", candidate=cand, error=str(exc))
            break
    return None


def _detect_intents(message: str) -> set[str]:
    low = message.lower()
    intents: set[str] = set()
    for intent, kws in _INTENT_KEYWORDS.items():
        for kw in kws:
            if re.search(r"\b" + re.escape(kw) + r"\b", low):
                intents.add(intent)
                break
    return intents


async def detect_route(message: str, entities: dict | None = None) -> RouteDecision:
    """Deterministically decide destination + which live domains to call."""
    destination = await _resolve_destination(message, entities)
    if not destination:
        return RouteDecision(destination=None)

    intents = _detect_intents(message)
    domains: list[str] = []
    for intent in intents:
        dom = _INTENT_TO_DOMAIN.get(intent)
        if dom and dom not in domains:
            domains.append(dom)
    if not domains:
        domains = list(_DEFAULT_DOMAINS)

    return RouteDecision(destination=destination, intents=intents, domains=domains)


# ── Gathering + context formatting ─────────────────────────────────────────────

def _chat_state_and_body(destination: str, entities: dict | None) -> tuple[dict, dict]:
    entities = entities or {}
    start = date.today() + timedelta(days=7)
    end = start + timedelta(days=3)
    state = {
        "destination": destination,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "num_travelers": 1,
        "preferences": {},
        "user_entities": entities,
    }
    body = {
        "destination": destination,
        "origin": entities.get("home_city"),
        "travel_dates": {"start": start.isoformat(), "end": end.isoformat()},
        "budget_currency": entities.get("budget_currency", "USD"),
        "interests": [],
    }
    return state, body


def _format_domain(domain: str, data: dict) -> str:
    """Turn a domain's data dict into a compact Markdown block for LLM grounding."""
    lines: list[str] = []
    if domain == "places":
        items = data.get("places_data") or []
        if items:
            lines.append("**Attractions (live):**")
            for p in items[:8]:
                area = p.get("area") or p.get("category") or ""
                suffix = f" — {area}" if area else ""
                lines.append(f"- {p.get('name','')}{suffix}")
    elif domain == "food":
        items = data.get("food_data") or []
        if items:
            lines.append("**Restaurants (live):**")
            for r in items[:8]:
                area = r.get("cuisine") or r.get("area") or ""
                suffix = f" — {area}" if area else ""
                lines.append(f"- {r.get('name','')}{suffix}")
    elif domain == "stays":
        items = data.get("lodging_data") or []
        if items:
            lines.append("**Hotels (live):**")
            for h in items[:6]:
                price = h.get("price") or h.get("price_per_night") or ""
                stars = h.get("stars") or ""
                star_s = f"{stars}★" if stars else ""
                price_s = f"${price}" if price else ""
                extra = " · ".join(x for x in (star_s, price_s) if x)
                suffix = f" ({extra})" if extra else ""
                lines.append(f"- {h.get('name','')}{suffix}")
    elif domain == "flights":
        fl = data.get("flights_data") or {}
        offers = fl.get("offers") or []
        if offers:
            lines.append("**Flights (live airlines/schedules; fares estimated):**")
            for o in offers[:5]:
                dur = o.get("duration") or ""
                price = o.get("price") or 0
                dur_s = f" — {dur}" if dur else ""
                price_s = f" — ~${price:.0f}" if price else ""
                name = f"{o.get('airline','')} {o.get('flight_number','')}".strip()
                lines.append(f"- {name}{dur_s}{price_s}")
    elif domain == "logistics":
        weather = data.get("weather_data") or []
        if weather:
            lines.append("**Weather (live forecast):**")
            for w in weather[:4]:
                cond = w.get("condition") or ""
                tmax = w.get("temp_max_c")
                tmin = w.get("temp_min_c")
                temp = f"{tmin}–{tmax}°C" if tmax is not None else ""
                lines.append(f"- {w.get('date','')}: {cond} {temp}".rstrip())
        events = data.get("events_data") or []
        if events:
            lines.append("**Events (live):**")
            for e in events[:5]:
                ev_date = e.get("date")
                date_s = f" — {ev_date}" if ev_date else ""
                lines.append(f"- {e.get('name','')}{date_s}")
    elif domain == "scrape":
        md = str(data.get("intel_md") or "").strip()
        if md:
            lines.append("**Fresh web intel (scraped):**")
            lines.append(md[:1500])
    return "\n".join(lines).strip()


async def gather_live(
    destination: str,
    domains: list[str],
    entities: dict | None = None,
) -> LiveResult:
    """Call the selected intel domains concurrently and build an LLM context block."""
    from backend.agents.intel import (
        _places, _food, _stays, _flights, _logistics, _scrape,
    )

    domain_fns = {
        "places": _places, "food": _food, "stays": _stays,
        "flights": _flights, "logistics": _logistics, "scrape": _scrape,
    }
    chosen = [d for d in domains if d in domain_fns] or list(_DEFAULT_DOMAINS)
    state, body = _chat_state_and_body(destination, entities)

    results = await asyncio.gather(
        *(domain_fns[d](state, body) for d in chosen),
        return_exceptions=True,
    )

    blocks: list[str] = []
    used_tools: list[str] = []
    sources: dict[str, str] = {}
    for dom, res in zip(chosen, results):
        if isinstance(res, Exception):
            logger.info("chat_live_domain_error", domain=dom, error=str(res))
            sources[dom] = "error"
            continue
        data, src = res
        sources[dom] = src
        used_tools.append(_DOMAIN_LABEL.get(dom, dom))
        block = _format_domain(dom, data)
        if block:
            blocks.append(block)

    live_domains = [d for d, s in sources.items() if s in ("n8n", "n8n-cached", "fallback")]
    fallback_domains = [d for d, s in sources.items() if s == "fallback"]
    any_fallback = bool(fallback_domains)
    all_fallback = bool(live_domains) and len(fallback_domains) == len(live_domains)

    context_md = ""
    if blocks:
        context_md = f"LIVE DATA for {destination} (fetched just now):\n\n" + "\n\n".join(blocks)

    return LiveResult(
        context_md=context_md,
        used_tools=used_tools,
        any_fallback=any_fallback,
        all_fallback=all_fallback,
        sources=sources,
        destination=destination,
    )

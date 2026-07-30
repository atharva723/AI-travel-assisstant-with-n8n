"""
backend/memory/entity_memory.py
---------------------------------
LLM-powered entity extractor.

After every user message, this module:
  1. Sends the message (+ recent context) to llama3.2 with a structured extraction prompt
  2. Parses the JSON response into typed fields
  3. Merges into the session's entity store via session_store.upsert_entities()

Extracted fields:
  name                    — "I'm Atharva" → "Atharva"
  home_city               — "I'm flying from Bangalore" → "Bangalore"
  budget_usd              — "I have $2000" / "₹50,000" → normalised to USD
  pace                    — "relaxed" / "moderate" / "packed"
  travel_style            — ["food", "culture", "adventure", ...]
  dietary_restrictions    — ["vegetarian", "vegan", "halal", ...]
  accessibility_needs     — ["wheelchair", "limited-walking", ...]
  companion_type          — "solo" / "couple" / "family" / "group"
  trip_duration_days      — "5 days" → 5
  preferred_accommodation — "budget" / "mid" / "luxury"

Design notes:
  - Runs as a background asyncio task so it never delays the streaming response
  - Uses a fast, targeted prompt (not the full travel system prompt)
  - Returns empty dict if nothing extractable — safe to call on every message
  - Currency normalisation converts common currencies to USD via hardcoded rates
    (good enough for preference storage; exact rates are in the currency tool)
"""

import asyncio
import json
import re
from typing import Any, Optional

import httpx
import structlog

logger = structlog.get_logger(__name__)

# ── Approximate exchange rates for budget normalisation ────────────────────────
# User says "₹50,000 budget" → we store ~600 USD
_TO_USD: dict[str, float] = {
    "usd": 1.0,    "eur": 1.09,   "gbp": 1.27,   "jpy": 0.0067,
    "inr": 0.012,  "aud": 0.65,   "cad": 0.74,   "sgd": 0.74,
    "thb": 0.028,  "aed": 0.27,   "brl": 0.20,   "mxn": 0.058,
}

_CURRENCY_SYMBOLS: dict[str, str] = {
    "$": "usd", "€": "eur", "£": "gbp", "¥": "jpy", "₹": "inr",
    "a$": "aud", "c$": "cad", "s$": "sgd", "฿": "thb",
}

# ── Extraction prompt ──────────────────────────────────────────────────────────

_EXTRACTION_PROMPT = """You are a travel preference extractor. Analyse the user message below and extract any travel preferences mentioned.

Return ONLY a valid JSON object with these optional fields (omit fields not mentioned):
{{
  "name": "string — user's first name if they introduce themselves",
  "home_city": "string — city they are travelling FROM",
  "budget_usd": integer — total trip budget in USD (convert if another currency),
  "pace": "relaxed|moderate|packed",
  "travel_style": ["culture","food","adventure","nature","luxury","budget","photography","nightlife","shopping","wellness"],
  "dietary_restrictions": ["vegetarian","vegan","halal","kosher","gluten-free","nut-free","dairy-free","pescatarian"],
  "accessibility_needs": ["wheelchair","limited-walking","no-stairs","hearing-impaired","visual-impaired"],
  "companion_type": "solo|couple|family|group",
  "trip_duration_days": integer,
  "preferred_accommodation": "budget|mid|luxury"
}}

Rules:
- Only include fields explicitly mentioned or clearly implied
- If budget is in another currency, convert to USD
- Return {{}} if nothing travel-related is mentioned
- Return ONLY the JSON object, no explanation

User message: {message}
Recent context: {context}"""


# ── Normalisation helpers ──────────────────────────────────────────────────────

def _normalise_budget(raw: Any) -> Optional[int]:
    """Convert various budget representations to integer USD."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    if isinstance(raw, str):
        # Remove commas and whitespace
        clean = raw.replace(",", "").replace(" ", "").lower()
        # Detect currency symbol prefix
        for sym, code in sorted(_CURRENCY_SYMBOLS.items(), key=lambda x: -len(x[0])):
            if clean.startswith(sym):
                clean = clean[len(sym):]
                rate = _TO_USD.get(code, 1.0)
                try:
                    return int(float(clean) * rate)
                except ValueError:
                    return None
        # Detect currency code suffix (e.g., "2000inr", "50000jpy")
        for code, rate in _TO_USD.items():
            if clean.endswith(code):
                try:
                    return int(float(clean[: -len(code)]) * rate)
                except ValueError:
                    return None
        # Plain number
        try:
            return int(float(clean))
        except ValueError:
            return None
    return None


def _clean_extracted(raw: dict) -> dict[str, Any]:
    """Validate and clean the LLM-extracted dict."""
    cleaned: dict[str, Any] = {}

    valid_pace   = {"relaxed", "moderate", "packed"}
    valid_styles = {"culture","food","adventure","nature","luxury","budget",
                    "photography","nightlife","shopping","wellness"}
    valid_dietary = {"vegetarian","vegan","halal","kosher","gluten-free",
                     "nut-free","dairy-free","pescatarian"}
    valid_access = {"wheelchair","limited-walking","no-stairs",
                    "hearing-impaired","visual-impaired"}
    valid_companion = {"solo","couple","family","group"}
    valid_accom = {"budget","mid","luxury"}

    if name := raw.get("name"):
        if isinstance(name, str) and 1 < len(name) < 50:
            cleaned["name"] = name.strip().title()

    if city := raw.get("home_city"):
        if isinstance(city, str):
            cleaned["home_city"] = city.strip().title()

    budget = _normalise_budget(raw.get("budget_usd"))
    if budget and 50 <= budget <= 500_000:
        cleaned["budget_usd"] = budget

    if pace := raw.get("pace"):
        if pace in valid_pace:
            cleaned["pace"] = pace

    if styles := raw.get("travel_style"):
        if isinstance(styles, list):
            cleaned["travel_style"] = [s for s in styles if s in valid_styles]

    if dietary := raw.get("dietary_restrictions"):
        if isinstance(dietary, list):
            cleaned["dietary_restrictions"] = [d for d in dietary if d in valid_dietary]

    if access := raw.get("accessibility_needs"):
        if isinstance(access, list):
            cleaned["accessibility_needs"] = [a for a in access if a in valid_access]

    if comp := raw.get("companion_type"):
        if comp in valid_companion:
            cleaned["companion_type"] = comp

    if days := raw.get("trip_duration_days"):
        try:
            d = int(days)
            if 1 <= d <= 365:
                cleaned["trip_duration_days"] = d
        except (TypeError, ValueError):
            pass

    if accom := raw.get("preferred_accommodation"):
        if accom in valid_accom:
            cleaned["preferred_accommodation"] = accom

    return cleaned


# ── Core extractor ─────────────────────────────────────────────────────────────

async def extract_entities(
    message: str,
    recent_history: list[dict],
    ollama_base_url: str,
    model: str,
) -> dict[str, Any]:
    """
    Call the LLM to extract travel entities from a user message.
    Returns a cleaned dict of extracted fields (may be empty).
    Never raises — returns {} on any error.
    """
    # Build a compact context string from the last 3 exchanges
    context_parts = []
    for msg in recent_history[-6:]:
        role = msg.get("role", "")
        content = msg.get("content", "")[:100]
        if role in ("user", "assistant"):
            context_parts.append(f"{role}: {content}")
    context = " | ".join(context_parts) if context_parts else "none"

    prompt = _EXTRACTION_PROMPT.format(
        message=message[:500],
        context=context[:300],
    )

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{ollama_base_url}/api/generate",
                json={
                    "model":       model,
                    "prompt":      prompt,
                    "stream":      False,
                    "temperature": 0.1,   # low temp for structured extraction
                },
            )
            resp.raise_for_status()
            raw_text = resp.json().get("response", "").strip()

        # Extract JSON from response (model may wrap in markdown)
        match = re.search(r"\{.*\}", raw_text, re.DOTALL)
        if not match:
            return {}

        raw_dict = json.loads(match.group())
        if not isinstance(raw_dict, dict):
            return {}

        extracted = _clean_extracted(raw_dict)

        if extracted:
            logger.info("entities_extracted", fields=list(extracted.keys()))

        return extracted

    except json.JSONDecodeError:
        logger.debug("entity_extraction_json_error", raw=raw_text[:100] if "raw_text" in dir() else "")
        return {}
    except Exception as exc:
        logger.warning("entity_extraction_failed", error=str(exc))
        return {}


# ── Background task wrapper ────────────────────────────────────────────────────

async def extract_and_store(
    session_id: str,
    message: str,
    recent_history: list[dict],
    ollama_base_url: str,
    model: str,
) -> None:
    """
    Extract entities from a message and persist them to SQLite.
    Designed to be fire-and-forget via asyncio.create_task().
    Never raises.
    """
    try:
        from backend.memory.session_store import get_session_store

        extracted = await extract_entities(message, recent_history, ollama_base_url, model)
        if extracted:
            store = await get_session_store()
            await store.upsert_entities(session_id, extracted)
            logger.info(
                "entities_stored",
                session_id=session_id,
                fields=list(extracted.keys()),
            )
    except Exception as exc:
        logger.warning("extract_and_store_failed", session_id=session_id, error=str(exc))


# ── User profile formatter ─────────────────────────────────────────────────────

def format_user_profile(entities: dict[str, Any]) -> str:
    """
    Convert entity dict to a compact profile block for injection into LLM prompts.

    Example output:
        User profile — Name: Atharva | Home: Bangalore | Budget: $2,000 USD
        Dietary: vegetarian | Style: food, culture | Companion: solo
    """
    if not entities:
        return ""

    parts: list[str] = []

    if name := entities.get("name"):
        parts.append(f"Name: {name}")
    if home := entities.get("home_city"):
        parts.append(f"Home: {home}")
    if budget := entities.get("budget_usd"):
        parts.append(f"Budget: ${budget:,} USD")
    if pace := entities.get("pace"):
        parts.append(f"Pace: {pace}")
    if comp := entities.get("companion_type"):
        parts.append(f"Travelling: {comp}")
    if days := entities.get("trip_duration_days"):
        parts.append(f"Duration: {days} days")
    if dietary := entities.get("dietary_restrictions"):
        parts.append(f"Dietary: {', '.join(dietary)}")
    if styles := entities.get("travel_style"):
        parts.append(f"Interests: {', '.join(styles)}")
    if access := entities.get("accessibility_needs"):
        parts.append(f"Accessibility: {', '.join(access)}")
    if accom := entities.get("preferred_accommodation"):
        parts.append(f"Accommodation: {accom}")

    if not parts:
        return ""

    return "👤 User profile — " + " | ".join(parts)
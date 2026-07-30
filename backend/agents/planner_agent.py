"""
backend/agents/planner_agent.py
---------------------------------
PlannerAgent — builds itinerary one day at a time.

Root problem with the previous version:
  Asking llama3.2 for 7 days of JSON in a single non-streaming call
  with httpx.ReadTimeout=180s still times out because the full response
  can be 3,000–8,000 tokens which takes 3–6 minutes on a laptop CPU.

Solution:
  1. Use langchain_ollama ChatOllama with streaming=True so tokens
     arrive continuously — connection never idles long enough to time out.
  2. Generate ONE day at a time — each call is ~400–800 tokens, takes
     15–30 seconds. Total for 7 days: 2–4 minutes but no timeout.
  3. Collect streamed text, parse JSON from each day, assemble the list.
"""

import json
import re
from datetime import date, timedelta

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

from backend.agents.state import (
    ItineraryState,
    STATUS_ENFORCING,
    logline,
    trip_duration,
)

logger = structlog.get_logger(__name__)

_PACE_DESC = {
    "relaxed": "2-3 activities per day — slow and easy",
    "moderate": "4-5 activities per day — balanced",
    "packed": "6+ activities per day — busy schedule",
}
_PACE_ACTS = {"relaxed": 2, "moderate": 4, "packed": 6}

_SYSTEM = """You are a travel planner that outputs ONLY valid JSON. 
Never add explanations, markdown, or text outside the JSON object.
Always start your response with {{ and end with }}."""

_DAY_PROMPT = """Plan Day {day_number} of a {total_days}-day trip to {destination}.

Date: {date}
Day theme: {theme}
Budget for this day: ${daily_budget:.0f}
Pace: {pace} ({pace_desc})
Dietary restrictions: {dietary}
Accommodation type: {accom}
Number of travelers: {num_travelers}

Destination knowledge:
{rag_snippet}

Weather: {weather_note}

{constraint_note}

Return ONLY this JSON object (no text before or after):
{{
  "day_number": {day_number},
  "date": "{date}",
  "theme": "{theme}",
  "activities": [
    {{
      "time": "09:00",
      "title": "Activity name",
      "description": "Brief description with specific venue details",
      "location": "Specific venue name",
      "area": "Neighbourhood name",
      "category": "attraction",
      "cost_usd": 15,
      "duration_hours": 2,
      "booking_required": false
    }}
  ],
  "meals": [
    {{
      "time": "08:00",
      "title": "Breakfast at [specific place]",
      "description": "What to order and why",
      "location": "Restaurant name",
      "area": "Neighbourhood",
      "category": "food",
      "cost_usd": 10,
      "duration_hours": 0.75,
      "dietary_notes": "{dietary_note}"
    }}
  ],
  "accommodation": {{
    "name": "Hotel name",
    "area": "Neighbourhood",
    "category": "{accom}",
    "cost_per_night_usd": {accom_cost}
  }},
  "estimated_cost_usd": {daily_budget:.0f}
}}

Include exactly {num_activities} activities and exactly 3 meals (breakfast 08:00, lunch 12:30, dinner 19:00).
All meal descriptions must mention if {dietary} options are available.
Respond with ONLY the JSON object:"""

# Day themes cycle
_THEMES = [
    "Arrival & First Impressions",
    "Historic Heart & Culture",
    "Local Food & Markets",
    "Nature, Parks & Hidden Gems",
    "Art, Museums & Architecture",
    "Neighbourhoods & Local Life",
    "Final Day & Farewell",
]

# Short knowledge snippet — capped to keep prompts small
def _rag_snippet(rag_context: str, max_chars: int = 1600) -> str:
    if not rag_context:
        return "Use your general knowledge of this destination."
    return rag_context[:max_chars].strip()


def _live_context(places: list, food: list) -> str:
    """Build a grounding block of REAL venue names for the day prompt."""
    lines: list[str] = []
    if places:
        lines.append("REAL attractions in this city — prefer these actual names/areas:")
        for p in places[:12]:
            lines.append(f"- {p.get('name','')} — {p.get('category','attraction')}, {p.get('area','')}")
    if food:
        lines.append("REAL restaurants — prefer these actual names:")
        for r in food[:10]:
            tags = ",".join(r.get("dietary_tags", []) or [])
            suffix = f" [{tags}]" if tags else ""
            lines.append(f"- {r.get('name','')} — {r.get('cuisine','')}, {r.get('area','')}{suffix}")
    if not lines:
        return "Use your general knowledge of this destination."
    return "\n".join(lines)


def _hotel_from_lodging(lodging: list, prefs: dict) -> dict | None:
    """Pick a real hotel (tool sorts cheapest-first, within budget) for the stay."""
    if not lodging:
        return None
    h = lodging[0]
    return {
        "name": h.get("name", "Hotel"),
        "area": h.get("area", ""),
        "category": prefs.get("preferred_accommodation", "mid"),
        "cost_per_night_usd": round(float(h.get("price_per_night_usd", 0) or 0), 2),
    }


def _apply_flights(itinerary: list, flights_data: dict) -> float:
    """Weave the cheapest flight into day 1's note + cost. Returns the added cost."""
    offers = (flights_data or {}).get("offers") or []
    if not itinerary or not offers:
        return 0.0
    cheapest = float(flights_data.get("cheapest_price", 0) or 0)
    if cheapest <= 0:
        return 0.0
    origin  = flights_data.get("origin", "home")
    airline = offers[0].get("airline", "")
    day1 = itinerary[0]
    note = f"✈ Flight from {origin}: from ${cheapest:.0f} round-trip ({airline})."
    day1["notes"] = (day1.get("notes", "") + " " + note).strip()
    day1["estimated_cost_usd"] = round(float(day1.get("estimated_cost_usd", 0) or 0) + cheapest, 2)
    return cheapest


def _apply_events(itinerary: list, events_data: list) -> int:
    """Append matching-date events to day activities. Returns injected count."""
    if not itinerary or not events_data:
        return 0

    days_by_date = {day.get("date"): day for day in itinerary if day.get("date")}
    added = 0
    for event in events_data or []:
        ev_date = event.get("date") if isinstance(event, dict) else None
        day = days_by_date.get(ev_date)
        if not day:
            continue

        venue = event.get("venue") or event.get("location") or ""
        genre = event.get("genre") or event.get("category") or "event"
        price = float(event.get("price_min_usd") or 0)
        day.setdefault("activities", []).append({
            "time": event.get("time") if event.get("time") and event.get("time") != "TBD" else "20:00",
            "title": event.get("name") or "Local event",
            "description": f"{venue} — {genre}".strip(" —"),
            "location": venue,
            "area": event.get("area") or event.get("city") or venue,
            "category": "event",
            "cost_usd": price,
            "duration_hours": 2.0,
            "booking_required": True,
        })
        day["estimated_cost_usd"] = round(float(day.get("estimated_cost_usd", 0) or 0) + price, 2)
        added += 1
    return added


def _extract_json_object(text: str) -> dict:
    """Extract first complete {...} JSON object from LLM output."""
    text = re.sub(r"```(?:json)?\s*", "", text)
    text = re.sub(r"```\s*", "", text).strip()

    start = text.find("{")
    if start == -1:
        raise ValueError(f"No JSON object in response: {text[:80]!r}")

    depth = 0
    for i, ch in enumerate(text[start:], start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                raw = text[start: i + 1]
                try:
                    return json.loads(raw)
                except json.JSONDecodeError:
                    # Fix trailing commas
                    fixed = re.sub(r",\s*([}\]])", r"\1", raw)
                    return json.loads(fixed)

    raise ValueError("Unmatched braces in LLM JSON output")


async def _generate_one_day(
    llm,
    day_number: int,
    total_days: int,
    destination: str,
    day_date: str,
    daily_budget: float,
    prefs: dict,
    rag_context: str,
    weather_day: dict,
    constraint_note: str,
) -> dict:
    """
    Generate a single day object using ChatOllama streaming.
    Collects streamed tokens then parses JSON.
    Falls back to minimal day on any error.
    """
    pace         = prefs.get("pace", "moderate")
    dietary      = prefs.get("dietary_restrictions", [])
    accom        = prefs.get("preferred_accommodation", "mid")
    num_trav     = prefs.get("num_travelers", 1)
    dietary_str  = ", ".join(dietary) if dietary else "none"
    dietary_note = ", ".join(dietary) + " options available" if dietary else ""
    num_acts     = _PACE_ACTS.get(pace, 4)

    # Accommodation cost estimate
    accom_costs  = {"budget": daily_budget * 0.25, "mid": daily_budget * 0.35, "luxury": daily_budget * 0.5}
    accom_cost   = round(accom_costs.get(accom, daily_budget * 0.35), 0)

    theme = _THEMES[day_number - 1] if day_number <= len(_THEMES) else f"Discover {destination}"
    if day_number == 1:
        theme = f"Arrival & First Impressions of {destination}"
    elif day_number == total_days:
        theme = f"Final Day — Farewell to {destination}"

    weather_note = ""
    if weather_day:
        weather_note = (
            f"{weather_day.get('emoji','')} {weather_day.get('condition','')} "
            f"{weather_day.get('temp_max_c','')}°C. {weather_day.get('planner_note','')}"
        )

    prompt = _DAY_PROMPT.format(
        day_number    = day_number,
        total_days    = total_days,
        destination   = destination,
        date          = day_date,
        theme         = theme,
        daily_budget  = daily_budget,
        pace          = pace,
        pace_desc     = _PACE_DESC.get(pace, "balanced"),
        num_activities= num_acts,
        dietary       = dietary_str,
        dietary_note  = dietary_note,
        accom         = accom,
        accom_cost    = int(accom_cost),
        num_travelers = num_trav,
        rag_snippet   = _rag_snippet(rag_context),
        weather_note  = weather_note or "Typical conditions expected.",
        constraint_note = constraint_note,
    )

    try:
        messages = [
            SystemMessage(content=_SYSTEM),
            HumanMessage(content=prompt),
        ]

        # Stream and collect
        full_text = ""
        async for chunk in llm.astream(messages):
            if chunk.content:
                full_text += chunk.content

        day_obj = _extract_json_object(full_text)

        # Ensure required fields exist
        day_obj.setdefault("day_number", day_number)
        day_obj.setdefault("date", day_date)
        day_obj.setdefault("theme", theme)
        day_obj.setdefault("activities", [])
        day_obj.setdefault("meals", [])
        day_obj.setdefault("estimated_cost_usd", daily_budget)

        return day_obj

    except Exception as exc:
        logger.warning(
            "day_generation_failed",
            day=day_number,
            error=str(exc),
        )
        return _fallback_day(
            day_number, total_days, destination, day_date,
            daily_budget, prefs, weather_day
        )


async def planner_agent_node(state: ItineraryState) -> ItineraryState:
    """
    LangGraph node — composes the itinerary one day at a time via streaming,
    grounded in the live data gathered by the parallel workers.
    """
    agent     = "PlannerAgent"
    prefs     = dict(state.get("preferences", {}))
    dest      = state.get("destination", "Unknown")
    start_str = state.get("start_date", date.today().isoformat())
    days      = trip_duration(state)
    budget    = prefs.get("budget_usd", 1000)
    daily_bdg = budget / max(days, 1)
    iteration = state.get("iteration_count", 0)
    new_iter  = iteration + 1

    prefs["num_travelers"] = state.get("num_travelers", 1)

    weather_data = state.get("weather_data", []) or []
    places_data  = state.get("places_data", []) or []
    food_data    = state.get("food_data", []) or []
    lodging_data = state.get("lodging_data", []) or []
    flights_data = state.get("flights_data", {}) or {}
    events_data  = state.get("events_data", []) or []

    knowledge = _live_context(places_data, food_data)
    intel_md = (state.get("intel_md") or "").strip()
    if intel_md:
        knowledge = f"{intel_md[:1200]}\n\n{knowledge}"

    logs = [logline(
        agent,
        f"composing {days} days from {len(places_data)} places, "
        f"{len(food_data)} restaurants, {len(lodging_data)} hotels",
    )]

    constraint_note = ""
    feedback = state.get("constraint_feedback", "")
    if feedback:
        constraint_note = f"IMPORTANT — honour this request:\n{feedback}"

    from backend.config import get_settings
    from langchain_ollama import ChatOllama
    settings = get_settings()

    llm = ChatOllama(
        base_url    = settings.ollama_base_url,
        model       = settings.ollama_model,
        temperature = 0.5,
        num_predict = 1500,   # enough for one day, not excessive
    )

    hotel = _hotel_from_lodging(lodging_data, prefs)

    start = date.fromisoformat(start_str)
    itinerary: list[dict] = []

    for i in range(days):
        day_date    = (start + timedelta(days=i)).isoformat()
        weather_day = weather_data[i] if i < len(weather_data) else {}

        logger.info("planner_generating_day", day=i + 1, total=days, dest=dest)

        day_obj = await _generate_one_day(
            llm          = llm,
            day_number   = i + 1,
            total_days   = days,
            destination  = dest,
            day_date     = day_date,
            daily_budget = daily_bdg,
            prefs        = prefs,
            rag_context  = knowledge,   # live venue grounding (not RAG)
            weather_day  = weather_day,
            constraint_note = constraint_note if i == 0 else "",
        )

        # Ground accommodation in a real hotel when available
        if hotel:
            day_obj["accommodation"] = dict(hotel)

        # Attach weather summary
        if weather_day:
            day_obj["weather_summary"] = (
                f"{weather_day.get('emoji','⛅')} "
                f"{weather_day.get('condition','')}, "
                f"{weather_day.get('temp_max_c','?')}°C"
            )
            day_obj["weather_emoji"] = weather_day.get("emoji", "⛅")
        else:
            day_obj.setdefault("weather_summary", "⛅ Check local forecast")
            day_obj.setdefault("weather_emoji", "⛅")

        itinerary.append(day_obj)

    # Weave flights into day 1 (note + cost)
    flight_cost = _apply_flights(itinerary, flights_data)
    if flight_cost:
        logs.append(logline(agent, f"added flight ~${flight_cost:.0f} to day 1"))

    event_count = _apply_events(itinerary, events_data)
    logs.append(logline(agent, f"added {event_count} events to matching days"))

    total_cost = sum(d.get("estimated_cost_usd", 0) for d in itinerary)

    logs.append(logline(agent, f"draft complete — {len(itinerary)} days, ~${total_cost:.0f} total"))

    return {
        "itinerary_draft":          itinerary,
        "total_estimated_cost_usd": total_cost,
        "status":                   STATUS_ENFORCING,
        "iteration_count":          new_iter,
        "agent_log":                logs,
    }


def _fallback_day(
    day_number: int,
    total_days: int,
    destination: str,
    day_date: str,
    daily_budget: float,
    prefs: dict,
    weather_day: dict,
) -> dict:
    """Minimal valid day object used when LLM generation fails for that day."""
    accom  = prefs.get("preferred_accommodation", "mid")
    dietary = prefs.get("dietary_restrictions", [])
    dietary_note = ", ".join(dietary) + " options available" if dietary else ""
    areas  = {
        "bangkok":   ["Sukhumvit","Old Town","Riverside","Chatuchak","Silom"],
        "tokyo":     ["Shinjuku","Asakusa","Shibuya","Harajuku","Ginza"],
        "paris":     ["Le Marais","Saint-Germain","Montmartre","Latin Quarter","Opéra"],
        "london":    ["Covent Garden","Southwark","Shoreditch","Notting Hill","Westminster"],
        "singapore": ["Marina Bay","Chinatown","Little India","Orchard","Sentosa"],
        "rome":      ["Trastevere","Centro Storico","Testaccio","Prati","Monti"],
        "barcelona": ["Gothic Quarter","Eixample","Barceloneta","Gràcia","El Born"],
        "dubai":     ["Downtown","Old Dubai","Marina","Jumeirah","Palm"],
        "sydney":    ["CBD","Bondi","Surry Hills","Newtown","Manly"],
        "new york":  ["Midtown","Lower Manhattan","Brooklyn","SoHo","Harlem"],
    }
    city_areas   = areas.get(destination.lower(), ["City Centre","Old Town","Waterfront","Cultural Quarter","Market District"])
    area         = city_areas[(day_number - 1) % len(city_areas)]
    theme        = _THEMES[day_number - 1] if day_number <= len(_THEMES) else f"Explore {destination}"
    accom_cost   = {"budget": daily_budget * 0.25, "mid": daily_budget * 0.35, "luxury": daily_budget * 0.5}.get(accom, daily_budget * 0.35)
    pace         = prefs.get("pace", "moderate")
    num_acts     = _PACE_ACTS.get(pace, 4)

    activities = []
    act_slots  = ["09:30","11:30","14:30","16:30","18:00"]
    for j in range(min(num_acts, len(act_slots))):
        activities.append({
            "time":             act_slots[j],
            "title":            f"Explore {area}" if j == 0 else f"Visit {area} highlights",
            "description":      f"Spend time discovering the {area} district of {destination}.",
            "location":         f"{area} main area",
            "area":             area,
            "category":         "attraction",
            "cost_usd":         round(daily_budget * 0.06, 2),
            "duration_hours":   2.0,
            "booking_required": False,
        })

    return {
        "day_number":         day_number,
        "date":               day_date,
        "theme":              theme,
        "weather_summary":    f"{weather_day.get('emoji','⛅')} {weather_day.get('condition','')}" if weather_day else "⛅ Check forecast",
        "weather_emoji":      weather_day.get("emoji", "⛅") if weather_day else "⛅",
        "activities":         activities,
        "meals": [
            {"time":"08:00","title":"Breakfast","description":f"Local breakfast.{' '+dietary_note if dietary_note else ''}","location":f"Café, {area}","area":area,"category":"food","cost_usd":round(daily_budget*0.08,2),"duration_hours":0.75,"dietary_notes":dietary_note},
            {"time":"12:30","title":"Lunch","description":f"Lunch at a local restaurant.{' '+dietary_note if dietary_note else ''}","location":f"Restaurant, {area}","area":area,"category":"food","cost_usd":round(daily_budget*0.12,2),"duration_hours":1.0,"dietary_notes":dietary_note},
            {"time":"19:30","title":"Dinner","description":f"Dinner.{' '+dietary_note if dietary_note else ''}","location":f"Restaurant, {area}","area":area,"category":"food","cost_usd":round(daily_budget*0.18,2),"duration_hours":1.5,"dietary_notes":dietary_note},
        ],
        "accommodation": {
            "name":               f"{destination.title()} {accom.title()} Hotel",
            "area":               area,
            "category":           accom,
            "cost_per_night_usd": round(accom_cost, 2),
        },
        "estimated_cost_usd": round(daily_budget, 2),
        "notes":              f"Explore {area} at your own pace.",
    }
"""
backend/routers/itinerary.py
------------------------------
Itinerary endpoints — Phase 5 live.

POST /itinerary/generate
  Triggers the full LangGraph multi-agent pipeline.
  Streams agent thoughts + final JSON via SSE.

GET  /itinerary/{id}
  Returns a saved itinerary from SQLite.

POST /itinerary/{id}/revise
  Re-runs the pipeline with a revision instruction injected as feedback.

GET  /itinerary/{id}/export
  Returns the itinerary as a downloadable JSON (PDF in Phase 6).
"""

import asyncio
import json
import uuid
from datetime import date

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from backend.limiter import limiter

logger = structlog.get_logger(__name__)
router = APIRouter()


# ── Request models ─────────────────────────────────────────────────────────────

class TravelPreferences(BaseModel):
    budget_usd: int = Field(default=2000, gt=0)
    pace: str = "moderate"
    travel_style: list[str] = []
    dietary_restrictions: list[str] = []
    accessibility_needs: list[str] = []
    companion_type: str = "solo"
    preferred_accommodation: str = "mid"


class ItineraryRequest(BaseModel):
    session_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    destination: str = Field(..., min_length=1)
    start_date: date
    end_date: date
    num_travelers: int = Field(default=1, ge=1, le=20)
    preferences: TravelPreferences = TravelPreferences()
    revision_instruction: str | None = None


# ── SSE streaming helpers ──────────────────────────────────────────────────────

def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def _sse_comment(text: str) -> str:
    return f": {text}\n\n"


async def _stream_pipeline(
    body: ItineraryRequest,
    user_entities: dict,
) -> "AsyncIterator[str]":
    """
    Async generator that runs the LangGraph pipeline and yields SSE frames:

    : meta {...}                      ← session info comment
    data: {"type":"agent_log", ...}   ← each agent thought as it happens
    data: {"type":"status", ...}      ← status transitions
    data: {"type":"result", ...}      ← final itinerary JSON
    data: {"type":"done"}             ← stream end
    """
    from backend.agents.state import build_initial_state
    from backend.agents.supervisor import run_itinerary_pipeline

    itinerary_id = str(uuid.uuid4())[:8]

    # Meta comment
    yield _sse_comment(json.dumps({
        "session_id": body.session_id,
        "itinerary_id": itinerary_id,
        "destination": body.destination,
    }))

    # Build initial state
    initial_state = build_initial_state(
        session_id    = body.session_id,
        itinerary_id  = itinerary_id,
        destination   = body.destination,
        start_date    = body.start_date.isoformat(),
        end_date      = body.end_date.isoformat(),
        num_travelers = body.num_travelers,
        preferences   = body.preferences.model_dump(),
        user_entities = user_entities,
    )

    # Inject revision instruction as initial feedback if revising
    if body.revision_instruction:
        initial_state["constraint_feedback"] = (
            f"User revision request: {body.revision_instruction}\n"
            "Please adjust the itinerary accordingly."
        )

    # Create log queue for streaming agent thoughts
    log_queue: asyncio.Queue = asyncio.Queue()

    # Run pipeline in background task
    pipeline_task = asyncio.create_task(
        run_itinerary_pipeline(initial_state, log_queue)
    )

    # Stream from queue until done
    while True:
        try:
            item = await asyncio.wait_for(log_queue.get(), timeout=600.0)
        except asyncio.TimeoutError:
            yield _sse({"type": "error", "content": "Pipeline timed out after 180s"})
            pipeline_task.cancel()
            break

        item_type = item.get("type")

        if item_type == "agent_log":
            yield _sse({"type": "agent_log", "content": item["content"]})

        elif item_type == "done":
            final_state = item.get("state", {})
            status      = final_state.get("status", "unknown")

            if status == "needs_clarification":
                yield _sse({
                    "type":     "clarification_needed",
                    "question": final_state.get("clarification_question", ""),
                })

            elif status in ("approved", "failed"):
                itinerary = final_state.get("final_itinerary") or final_state.get("itinerary_draft", [])

                # Persist to SQLite
                try:
                    await _save_itinerary(
                        itinerary_id  = itinerary_id,
                        session_id    = body.session_id,
                        destination   = body.destination,
                        start_date    = body.start_date.isoformat(),
                        end_date      = body.end_date.isoformat(),
                        itinerary     = itinerary,
                        total_cost    = final_state.get("total_estimated_cost_usd", 0),
                        cost_breakdown= final_state.get("cost_breakdown", {}),
                        violations    = final_state.get("constraint_violations", []),
                    )
                except Exception as exc:
                    logger.warning("itinerary_save_failed", error=str(exc))

                yield _sse({
                    "type":            "result",
                    "itinerary_id":    itinerary_id,
                    "destination":     body.destination,
                    "start_date":      body.start_date.isoformat(),
                    "end_date":        body.end_date.isoformat(),
                    "days":            itinerary,
                    "total_cost_usd":  final_state.get("total_estimated_cost_usd", 0),
                    "cost_breakdown":  final_state.get("cost_breakdown", {}),
                    "violations":      final_state.get("constraint_violations", []),
                    "agent_log":       final_state.get("agent_log", []),
                    "status":          status,
                })

            yield _sse({"type": "done"})
            break


# ── SQLite persistence ─────────────────────────────────────────────────────────

async def _save_itinerary(
    itinerary_id: str,
    session_id: str,
    destination: str,
    start_date: str,
    end_date: str,
    itinerary: list,
    total_cost: float,
    cost_breakdown: dict,
    violations: list,
) -> None:
    """Persist itinerary to SQLite for later retrieval."""
    import aiosqlite
    from backend.config import get_settings
    from pathlib import Path

    settings = get_settings()
    db_path  = settings.db_path
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    async with aiosqlite.connect(db_path) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS itineraries (
                itinerary_id   TEXT PRIMARY KEY,
                session_id     TEXT NOT NULL,
                destination    TEXT NOT NULL,
                start_date     TEXT NOT NULL,
                end_date       TEXT NOT NULL,
                itinerary_json TEXT NOT NULL,
                total_cost_usd REAL,
                cost_breakdown TEXT,
                violations     TEXT,
                created_at     TEXT NOT NULL
            )
        """)
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        await db.execute("""
            INSERT OR REPLACE INTO itineraries
                (itinerary_id, session_id, destination, start_date, end_date,
                 itinerary_json, total_cost_usd, cost_breakdown, violations, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            itinerary_id, session_id, destination, start_date, end_date,
            json.dumps(itinerary), total_cost,
            json.dumps(cost_breakdown), json.dumps(violations), now,
        ))
        await db.commit()


async def _load_itinerary(itinerary_id: str) -> dict | None:
    import aiosqlite
    from backend.config import get_settings

    settings = get_settings()
    try:
        async with aiosqlite.connect(settings.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM itineraries WHERE itinerary_id = ?", (itinerary_id,)
            ) as cur:
                row = await cur.fetchone()
        if not row:
            return None
        data = dict(row)
        data["days"]           = json.loads(data.pop("itinerary_json", "[]"))
        data["cost_breakdown"] = json.loads(data.get("cost_breakdown") or "{}")
        data["violations"]     = json.loads(data.get("violations") or "[]")
        return data
    except Exception:
        return None


# ── Routes ─────────────────────────────────────────────────────────────────────

@router.post("/generate")
@limiter.limit("10/minute")
async def generate_itinerary(request: Request, body: ItineraryRequest) -> None:
    """
    Generate a personalised itinerary via the LangGraph multi-agent pipeline.

    Streams agent thoughts + final itinerary as Server-Sent Events.

    SSE frame types:
      agent_log           — real-time agent thinking (stream to UI)
      clarification_needed — not enough info; question in 'question' field
      result              — final itinerary in 'days' field (list of day objects)
      done                — stream complete
      error               — something went wrong
    """
    logger.info(
        "itinerary_generate",
        destination=body.destination,
        days=(body.end_date - body.start_date).days,
        budget=body.preferences.budget_usd,
    )

    # Load user profile from memory
    user_entities: dict = {}
    try:
        from backend.memory.session_store import get_session_store
        store = await get_session_store()
        user_entities = await store.get_entities(body.session_id)
    except Exception as exc:
        logger.warning("user_entities_load_failed", error=str(exc))

    return StreamingResponse(
        _stream_pipeline(body, user_entities),
        media_type="text/event-stream",
        headers={
            "Cache-Control":     "no-cache",
            "X-Accel-Buffering": "no",
            "Connection":        "keep-alive",
        },
    )


@router.get("/{itinerary_id}")
async def get_itinerary(itinerary_id: str) -> None:
    """Fetch a previously generated itinerary by ID."""
    data = await _load_itinerary(itinerary_id)
    if not data:
        return JSONResponse(
            status_code=404,
            content={"error": f"Itinerary {itinerary_id!r} not found"},
        )
    return JSONResponse(data)


@router.post("/{itinerary_id}/revise")
@limiter.limit("10/minute")
async def revise_itinerary(
    request: Request,
    itinerary_id: str,
    body: ItineraryRequest,
) -> None:
    """
    Revise an existing itinerary with a new instruction.
    Re-runs the full pipeline with the revision instruction as initial feedback.
    """
    logger.info("itinerary_revise", itinerary_id=itinerary_id,
                instruction=body.revision_instruction)

    user_entities: dict = {}
    try:
        from backend.memory.session_store import get_session_store
        store = await get_session_store()
        user_entities = await store.get_entities(body.session_id)
    except Exception:
        pass

    return StreamingResponse(
        _stream_pipeline(body, user_entities),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/{itinerary_id}/export")
async def export_itinerary(itinerary_id: str, fmt: str = "json") -> None:
    """
    Export itinerary as JSON (Phase 5) or PDF (Phase 6).
    """
    data = await _load_itinerary(itinerary_id)
    if not data:
        return JSONResponse(
            status_code=404,
            content={"error": f"Itinerary {itinerary_id!r} not found"},
        )

    if fmt == "json":
        from fastapi.responses import Response
        return Response(
            content=json.dumps(data, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f"attachment; filename=itinerary_{itinerary_id}.json"},
        )

    # PDF — Phase 6
    return JSONResponse(
        status_code=501,
        content={"message": "PDF export implemented in Phase 6."},
    )
"""
backend/routers/memory.py
--------------------------
REST endpoints for reading and managing session memory.

GET  /memory/{session_id}          — full profile + history + summary
GET  /memory/{session_id}/entities — just the extracted user facts
GET  /memory/{session_id}/summary  — conversation summary
DELETE /memory/{session_id}        — wipe everything for this session
GET  /memory                       — list all active sessions (admin)
"""

import structlog
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from backend.limiter import limiter

logger = structlog.get_logger(__name__)
router = APIRouter()


@router.get("")
async def list_sessions(limit: int = Query(default=20, ge=1, le=100)) -> None:
    """List all active sessions (most recent first)."""
    try:
        from backend.memory.session_store import get_session_store
        store = await get_session_store()
        sessions = await store.list_sessions(limit=limit)
        return JSONResponse({"sessions": sessions, "count": len(sessions)})
    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": str(exc)})


@router.get("/{session_id}")
async def get_full_memory(session_id: str, history_limit: int = Query(default=20)) -> None:
    """
    Return everything stored for a session:
    - Extracted user profile (entities)
    - Recent message history
    - Conversation summary (if generated)
    """
    try:
        from backend.memory.entity_memory import format_user_profile
        from backend.memory.session_store import get_session_store

        store    = await get_session_store()
        entities = await store.get_entities(session_id)
        history  = await store.get_history(session_id, limit=history_limit)
        summary  = await store.get_summary(session_id)

        return JSONResponse({
            "session_id":       session_id,
            "message_count":    await store.get_message_count(session_id),
            "profile": {
                "entities":        entities,
                "profile_summary": format_user_profile(entities),
            },
            "recent_history": history,
            "conversation_summary": summary,
        })
    except Exception as exc:
        logger.exception("get_memory_error", session_id=session_id, error=str(exc))
        return JSONResponse(status_code=500, content={"error": str(exc)})


@router.get("/{session_id}/entities")
async def get_entities(session_id: str) -> None:
    """
    Return just the extracted user facts for a session.

    Example response:
        {
          "session_id": "abc-123",
          "entities": {
            "name": "Atharva",
            "budget_usd": 2000,
            "dietary_restrictions": ["vegetarian"],
            "travel_style": ["food", "culture"]
          },
          "profile_summary": "👤 User profile — Name: Atharva | Budget: $2,000 USD | ..."
        }
    """
    try:
        from backend.memory.entity_memory import format_user_profile
        from backend.memory.session_store import get_session_store

        store    = await get_session_store()
        entities = await store.get_entities(session_id)

        return JSONResponse({
            "session_id":       session_id,
            "entities":         entities,
            "profile_summary":  format_user_profile(entities),
        })
    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": str(exc)})


@router.get("/{session_id}/summary")
async def get_summary(session_id: str) -> None:
    """Return the conversation summary for a session (generated after 20+ messages)."""
    try:
        from backend.memory.session_store import get_session_store
        store   = await get_session_store()
        summary = await store.get_summary(session_id)

        if not summary:
            count = await store.get_message_count(session_id)
            return JSONResponse({
                "session_id": session_id,
                "summary":    None,
                "note": f"No summary yet ({count} messages). Summary generated after 20 messages.",
            })

        return JSONResponse({"session_id": session_id, **summary})
    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": str(exc)})


@router.delete("/{session_id}")
async def delete_session(session_id: str) -> None:
    """
    Delete all stored data for a session:
    messages, entities, and conversation summary.
    """
    try:
        from backend.memory.session_store import get_session_store
        store = await get_session_store()
        await store.delete_session(session_id)
        logger.info("session_deleted_via_api", session_id=session_id)
        return JSONResponse({"session_id": session_id, "deleted": True})
    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": str(exc)})


@router.post("/{session_id}/trigger-summary")
@limiter.limit("5/minute")
async def trigger_summary(request: Request, session_id: str) -> None:
    """
    Manually trigger conversation summarisation for a session.
    Normally this happens automatically when history exceeds 20 messages.
    """
    try:
        from backend.config import get_settings
        from backend.memory.summary_memory import summarise_session

        settings = get_settings()
        summary  = await summarise_session(session_id, settings.ollama_base_url, settings.ollama_model)

        if summary:
            return JSONResponse({"session_id": session_id, "summary": summary, "generated": True})
        else:
            count_msg = "Not enough messages to summarise (need 4+)."
            return JSONResponse({"session_id": session_id, "summary": None, "note": count_msg})

    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": str(exc)})

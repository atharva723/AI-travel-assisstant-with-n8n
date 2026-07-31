"""
backend/routers/chat.py
------------------------
Chat endpoints — Phase 4: full memory integration.

POST /chat
  1. Saves user message to SQLite
  2. Fires entity extraction as background task (non-blocking)
  3. Passes session_id to the RAG chain (which loads history + profile from DB)
  4. Streams response, collects full text
  5. Saves assistant reply to SQLite after stream completes

GET  /chat/history/{session_id}  — return stored message history
DELETE /chat/{session_id}        — clear session history
GET  /chat/diagnose              — RAG diagnostic (staged health check)
"""

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import AsyncIterator, Literal

import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from pydantic import BaseModel, Field

from backend.config import Settings, get_settings
from backend.limiter import limiter

logger = structlog.get_logger(__name__)
router = APIRouter()

# Friendly labels for the "using live tools" UI indicator.
_DOMAIN_UI = {
    "places": "attractions",
    "food": "restaurants",
    "stays": "hotels",
    "flights": "flights",
    "logistics": "weather & events",
    "scrape": "local web intel",
}


# ── Request models ─────────────────────────────────────────────────────────────

class ChatMessage(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ChatRequest(BaseModel):
    session_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    message: str = Field(..., min_length=1, max_length=8000)
    history: list[ChatMessage] = Field(default_factory=list)
    use_rag: bool = True
    city_hint: str | None = None


# ── SSE stream ─────────────────────────────────────────────────────────────────

async def _sse_stream(
    session_id: str,
    message: str,
    history: list[ChatMessage],
    city_hint: str | None,
    settings: Settings,
) -> AsyncIterator[str]:
    from backend.rag.chain import get_rag_chain

    chain = get_rag_chain()

    # Fallback history (used if SQLite has no history yet)
    history_dicts = [
        {"role": m.role, "content": m.content}
        for m in history
        if m.role in ("user", "assistant")
    ]

    # SSE metadata comment
    meta = json.dumps({
        "session_id": session_id,
        "model": settings.ollama_model,
        "phase": "4-memory",
    })
    yield f": meta {meta}\n\n"

    # ── Live-data routing (deterministic): destination + intent → n8n flows ────
    live_context: str | None = None
    if settings.chat_use_n8n:
        try:
            entities: dict = {}
            try:
                from backend.memory.session_store import get_session_store
                store = await get_session_store()
                entities = await store.get_entities(session_id) or {}
            except Exception:
                entities = {}

            from backend.rag.live_router import detect_route, gather_live

            route = await detect_route(message, entities)
            if route.is_live:
                # Tell the UI which live tools are being consulted (transient).
                yield f"data: {json.dumps({'type': 'status', 'tools': [_DOMAIN_UI.get(d, d) for d in route.domains], 'destination': route.destination})}\n\n"

                live = await gather_live(route.destination, route.domains, entities)
                live_context = live.context_md or None

                # Disclaimer when live data was served from the offline fallback.
                if live.any_fallback:
                    down = [
                        _DOMAIN_UI.get(d, d)
                        for d, s in live.sources.items() if s == "fallback"
                    ]
                    if live.all_fallback or not live_context:
                        text = (
                            "⚠️ Our live travel services are temporarily unavailable — "
                            "here is a relevant answer from our offline knowledge instead."
                        )
                    else:
                        text = (
                            "⚠️ Some live services (" + ", ".join(down) + ") are down; "
                            "those parts use offline estimates."
                        )
                    yield f"data: {json.dumps({'type': 'disclaimer', 'text': text})}\n\n"
        except Exception as exc:
            logger.warning("chat_live_route_failed", error=str(exc))

    # Collect full reply so we can save it to SQLite after the stream
    full_reply_parts: list[str] = []

    try:
        async for chunk in chain.astream(
            query=message,
            history=history_dicts,
            top_k=settings.retrieval_top_k,
            city_hint=city_hint,
            session_id=session_id,        # Phase 4: passes session to chain
            live_context=live_context,
        ):
            full_reply_parts.append(chunk)
            payload = json.dumps({"content": chunk, "done": False})
            yield f"data: {payload}\n\n"

    except Exception as exc:
        logger.exception("sse_stream_error", error=str(exc))
        err_payload = json.dumps({"content": f"\n\n⚠️ Stream error: {exc}", "done": False})
        yield f"data: {err_payload}\n\n"

    yield f"data: {json.dumps({'content': '', 'done': True})}\n\n"

    # ── Persist assistant reply to SQLite ──────────────────────────────────────
    full_reply = "".join(full_reply_parts).strip()
    if full_reply:
        try:
            from backend.memory.session_store import get_session_store
            store = await get_session_store()
            await store.save_message(session_id, "assistant", full_reply)
        except Exception as exc:
            logger.warning("save_assistant_reply_failed", error=str(exc))


# ── Routes ─────────────────────────────────────────────────────────────────────

@router.post("")
@limiter.limit("30/minute")
async def chat(
    request: Request,
    body: ChatRequest,
    settings: Settings = Depends(get_settings),
) -> None:
    """
    Main chat endpoint — Phase 4.

    On each request:
      1. User message saved to SQLite
      2. Entity extraction fired as background task
      3. Chain loads user profile + history from SQLite
      4. RAG retrieval + LLM streaming
      5. Assistant reply saved to SQLite after stream
    """
    log = logger.bind(session_id=body.session_id)
    log.info("chat_request")

    # ── 1. Save user message to SQLite ────────────────────────────────────────
    try:
        from backend.memory.session_store import get_session_store
        store = await get_session_store()
        await store.save_message(body.session_id, "user", body.message)
    except Exception as exc:
        logger.warning("save_user_message_failed", error=str(exc))

    # ── 2. Fire entity extraction as background task ───────────────────────────
    try:
        from backend.memory.entity_memory import extract_and_store
        recent = [
            {"role": m.role, "content": m.content}
            for m in body.history[-6:]
            if m.role in ("user", "assistant")
        ]
        asyncio.create_task(
            extract_and_store(
                session_id=body.session_id,
                message=body.message,
                recent_history=recent,
                ollama_base_url=settings.ollama_base_url,
                model=settings.ollama_model,
            )
        )
    except Exception as exc:
        logger.warning("entity_task_failed", error=str(exc))

    # ── 3. Stream response ─────────────────────────────────────────────────────
    return StreamingResponse(
        _sse_stream(
            session_id=body.session_id,
            message=body.message,
            history=body.history,
            city_hint=body.city_hint,
            settings=settings,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/history/{session_id}")
async def get_history(session_id: str, limit: int = 50) -> None:
    """Return stored message history for a session."""
    try:
        from backend.memory.session_store import get_session_store
        store   = await get_session_store()
        history = await store.get_history(session_id, limit=limit)
        entities = await store.get_entities(session_id)
        summary  = await store.get_summary(session_id)
        return JSONResponse({
            "session_id": session_id,
            "message_count": len(history),
            "history": history,
            "entities": entities,
            "summary": summary,
        })
    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": str(exc)})


@router.delete("/{session_id}")
async def clear_session(session_id: str) -> None:
    """Delete all history, entities, and summary for a session."""
    try:
        from backend.memory.session_store import get_session_store
        store = await get_session_store()
        await store.delete_session(session_id)
        return JSONResponse({"session_id": session_id, "cleared": True})
    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": str(exc)})


@router.get("/profile/{session_id}")
async def get_profile(session_id: str) -> None:
    """Return the extracted user profile (entities) for a session."""
    try:
        from backend.memory.session_store import get_session_store
        from backend.memory.entity_memory import format_user_profile
        store    = await get_session_store()
        entities = await store.get_entities(session_id)
        return JSONResponse({
            "session_id": session_id,
            "entities": entities,
            "profile_summary": format_user_profile(entities),
        })
    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": str(exc)})


# ── Diagnostic endpoint ────────────────────────────────────────────────────────

@router.get("/diagnose")
async def diagnose_rag(
    query: str = "best ramen in tokyo",
    settings: Settings = Depends(get_settings),
) -> None:
    """
    Staged RAG diagnostic — tests each component separately.
    GET /chat/diagnose?query=best+ramen+in+tokyo
    """
    import time
    import traceback as tb_mod
    from pathlib import Path

    report: dict = {"query": query, "stages": {}, "overall": "unknown", "recommendation": ""}

    # Stage 1: Files on disk
    try:
        from backend.rag.retriever import VS_DIR
        for fname in ["travel.index", "metadata.json"]:
            p = VS_DIR / fname
            report["stages"][f"file_{fname}"] = {
                "ok": p.exists(),
                "size_kb": round(p.stat().st_size / 1024, 1) if p.exists() else 0,
            }
        all_files_ok = all(v["ok"] for v in report["stages"].values())
        report["stages"]["all_files_present"] = all_files_ok
    except Exception as exc:
        report["stages"]["file_check_error"] = str(exc)
        all_files_ok = False

    # Stage 2: Load index
    t0 = time.perf_counter()
    try:
        from backend.rag.retriever import _store
        _store.load()
        report["stages"]["index_load"] = {
            "ok": True,
            "vectors": _store.faiss.ntotal,
            "chunks": len(_store.meta),
            "ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        index_ok = True
    except Exception as exc:
        report["stages"]["index_load"] = {"ok": False, "error": str(exc)}
        index_ok = False

    # Stage 3: Retrieval (needs Ollama for the query embedding — checked below)

    # Stage 4: Ollama reachable
    t0 = time.perf_counter()
    try:
        import httpx
        resp = httpx.get(f"{settings.ollama_base_url}/api/tags", timeout=5.0)
        resp.raise_for_status()
        models = [m["name"] for m in resp.json().get("models", [])]
        report["stages"]["ollama_reachable"] = {
            "ok": True, "models": models,
            "ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        ollama_ok = True
    except Exception as exc:
        report["stages"]["ollama_reachable"] = {"ok": False, "error": str(exc)}
        ollama_ok = False

    # Stage 5: Embed model present
    embed_available = False
    if ollama_ok:
        models_list = report["stages"]["ollama_reachable"].get("models", [])
        embed_available = any(settings.ollama_embed_model in m for m in models_list)
        report["stages"]["embed_model"] = {
            "ok": embed_available,
            "model": settings.ollama_embed_model,
            "hint": f"Run: ollama pull {settings.ollama_embed_model}" if not embed_available else "ready",
        }

    # Stage 6: Embedding call
    if ollama_ok and embed_available:
        t0 = time.perf_counter()
        try:
            import httpx
            resp = httpx.post(
                f"{settings.ollama_base_url}/api/embed",
                json={"model": settings.ollama_embed_model, "input": "test"},
                timeout=120.0,
            )
            resp.raise_for_status()
            emb = resp.json().get("embeddings", [[]])[0]
            ms  = round((time.perf_counter() - t0) * 1000, 1)
            report["stages"]["embed_call"] = {
                "ok": True, "dim": len(emb), "ms": ms,
                "note": "slow first call — model loading" if ms > 10000 else "fast",
            }
            embed_ok = True
        except Exception as exc:
            report["stages"]["embed_call"] = {"ok": False, "error": str(exc)}
            embed_ok = False
    else:
        embed_ok = False

    # Stage 7: SQLite memory
    t0 = time.perf_counter()
    try:
        from backend.memory.session_store import get_session_store
        store = await get_session_store()
        report["stages"]["sqlite_memory"] = {
            "ok": True,
            "db_path": settings.db_path,
            "ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    except Exception as exc:
        report["stages"]["sqlite_memory"] = {"ok": False, "error": str(exc)}

    # Verdict
    if not all_files_ok:
        report["overall"] = "FAIL — index files missing"
        report["recommendation"] = "Run: python -m backend.rag.ingest"
    elif not index_ok:
        report["overall"] = "FAIL — index failed to load"
        report["recommendation"] = "Run: python -m backend.rag.ingest --rebuild"
    elif not ollama_ok:
        report["overall"] = "FAIL — Ollama not reachable"
        report["recommendation"] = "Start Ollama: ollama serve"
    elif not embed_available:
        report["overall"] = f"FAIL — embed model missing"
        report["recommendation"] = f"Run: ollama pull {settings.ollama_embed_model}"
    elif not embed_ok:
        report["overall"] = "FAIL — embedding call failed"
        report["recommendation"] = "Check Ollama logs"
    else:
        report["overall"] = "OK — all RAG + memory components healthy"
        report["recommendation"] = "/chat will return grounded, personalised responses."

    return JSONResponse(report)
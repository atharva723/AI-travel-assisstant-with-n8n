"""
backend/memory/summary_memory.py
----------------------------------
Rolling conversation compressor.

Problem: LLM context windows have limits. After 20+ messages, sending the
full history in every request gets slow and expensive.

Solution: Once a session exceeds SUMMARY_THRESHOLD messages, compress the
older portion into a rolling summary. Only the summary + the last
RECENT_WINDOW messages are sent to the LLM.

Flow:
  1. After saving a message, check message count
  2. If count > SUMMARY_THRESHOLD: call _summarise() on older messages
  3. Save summary to conversation_summaries table
  4. On next /chat request: load summary + last RECENT_WINDOW messages
     instead of the full history

The summary is injected into the system prompt as:
    "Conversation so far: <summary>"
"""

from typing import Optional

import httpx
import structlog

logger = structlog.get_logger(__name__)

SUMMARY_THRESHOLD = 20   # trigger summarisation after this many messages
RECENT_WINDOW     = 8    # always keep this many recent messages in full
MAX_SUMMARY_CHARS = 800  # cap the summary length

_SUMMARY_PROMPT = """You are a travel planning assistant summarising a conversation.

Write a concise summary (3-5 sentences) of the conversation below, focusing on:
- Where the user wants to travel
- Their confirmed preferences (budget, dates, dietary needs, travel style)
- Any specific requests or constraints mentioned
- Decisions or plans already made

Conversation:
{history}

Summary (3-5 sentences, factual, no filler):"""


async def should_summarise(session_id: str) -> bool:
    """Return True if this session needs summarisation."""
    from backend.memory.session_store import get_session_store
    store = await get_session_store()
    count = await store.get_message_count(session_id)
    return count > SUMMARY_THRESHOLD


async def summarise_session(
    session_id: str,
    ollama_base_url: str,
    model: str,
) -> Optional[str]:
    """
    Summarise the older messages in a session.
    Saves the summary to the DB and returns the summary text.
    Returns None if summarisation is not needed or fails.
    """
    from backend.memory.session_store import get_session_store

    store = await get_session_store()
    count = await store.get_message_count(session_id)

    if count <= SUMMARY_THRESHOLD:
        return None

    # Get all messages except the most recent RECENT_WINDOW
    all_history = await store.get_history(session_id, limit=count)
    older_messages = all_history[: -RECENT_WINDOW] if len(all_history) > RECENT_WINDOW else []

    if len(older_messages) < 4:
        return None

    # Format for the prompt
    history_text = "\n".join(
        f"{m['role'].upper()}: {m['content'][:200]}"
        for m in older_messages
    )

    prompt = _SUMMARY_PROMPT.format(history=history_text[:3000])

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{ollama_base_url}/api/generate",
                json={
                    "model":       model,
                    "prompt":      prompt,
                    "stream":      False,
                    "temperature": 0.3,
                },
            )
            resp.raise_for_status()
            summary = resp.json().get("response", "").strip()

        if not summary:
            return None

        # Cap length
        if len(summary) > MAX_SUMMARY_CHARS:
            summary = summary[:MAX_SUMMARY_CHARS] + "..."

        # Persist to DB — covers_up_to is the count of older messages summarised
        await store.save_summary(session_id, summary, covers_up_to=len(older_messages))

        logger.info(
            "session_summarised",
            session_id=session_id,
            messages_covered=len(older_messages),
            summary_len=len(summary),
        )
        return summary

    except Exception as exc:
        logger.warning("summarisation_failed", session_id=session_id, error=str(exc))
        return None


async def get_context_for_llm(
    session_id: str,
    ollama_base_url: str,
    model: str,
) -> tuple[Optional[str], list[dict]]:
    """
    Return (summary_text_or_None, recent_messages_list) for injection
    into the LLM prompt.

    If the session is long, returns the saved summary + last RECENT_WINDOW messages.
    If the session is short, returns None + full history.
    """
    from backend.memory.session_store import get_session_store

    store = await get_session_store()
    count = await store.get_message_count(session_id)

    if count <= SUMMARY_THRESHOLD:
        # Short session — return full history, no summary needed
        history = await store.get_history(session_id, limit=SUMMARY_THRESHOLD)
        return None, history

    # Long session — check for existing summary
    existing_summary = await store.get_summary(session_id)

    if not existing_summary:
        # Summarise in background (non-blocking for this request)
        import asyncio
        asyncio.create_task(
            summarise_session(session_id, ollama_base_url, model)
        )

    # Return the existing summary (may be from a previous turn) + recent messages
    summary_text = existing_summary["summary"] if existing_summary else None
    recent = await store.get_history(session_id, limit=RECENT_WINDOW)

    return summary_text, recent
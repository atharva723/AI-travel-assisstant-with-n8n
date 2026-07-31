"""
backend/rag/chain.py
---------------------
RAG chain with Phase 4 memory integration.

Each request now:
  1. Loads session history from SQLite (or uses provided history)
  2. Loads user profile (entities) from SQLite
  3. Injects user profile into the system prompt
  4. Retrieves relevant chunks via FAISS + BM25 + reranker
  5. Assembles context + profile + history + query → LLM
  6. Streams response tokens back

The user profile block looks like:
    👤 User profile — Name: Atharva | Budget: $2,000 USD | Dietary: vegetarian
"""

import asyncio
from typing import AsyncIterator, Optional

import structlog

logger = structlog.get_logger(__name__)

RERANK_SCORE_THRESHOLD = -2.0
MAX_CONTEXT_CHARS      = 6000

RAG_SYSTEM_PROMPT = """You are an expert AI travel planner with access to a curated \
knowledge base of detailed city guides. You help users plan personalised, practical, \
and memorable trips.

When answering:
1. Prioritise information from the KNOWLEDGE BASE CONTEXT provided below
2. Be specific: use real names, actual prices/costs, real neighbourhoods
3. When context doesn't cover something, say so briefly and use your general knowledge
4. Format itineraries with day headers, times, and cost estimates
5. Always use the user's stored preferences (budget, dietary needs, travel style)
6. Address the user by name if you know it

Current date: {current_date}
{user_profile}"""

CONTEXT_BLOCK = "[Source {i}: {city} — {section}]\n{text}\n"

CONTEXT_WRAPPER = """
=== KNOWLEDGE BASE CONTEXT ===
{blocks}
=== END CONTEXT ===

"""

SUMMARY_BLOCK = """
=== CONVERSATION SUMMARY ===
{summary}
=== END SUMMARY ===

"""


# ── Context assembly ──────────────────────────────────────────────────────────

def _assemble_context(chunks: list) -> str:
    filtered = [c for c in chunks if c.rerank_score >= RERANK_SCORE_THRESHOLD]
    if not filtered:
        return ""

    blocks, total = [], 0
    for i, chunk in enumerate(filtered, 1):
        block = CONTEXT_BLOCK.format(
            i=i,
            city=chunk.city.title(),
            section=chunk.section,
            text=chunk.text.strip(),
        )
        if total + len(block) > MAX_CONTEXT_CHARS:
            break
        blocks.append(block)
        total += len(block)

    return CONTEXT_WRAPPER.format(blocks="\n".join(blocks))


# ── Message building ──────────────────────────────────────────────────────────

def _build_messages(
    query: str,
    context: str,
    history: list[dict],
    current_date: str,
    user_profile: str,
    conversation_summary: Optional[str],
    live_context: Optional[str] = None,
) -> list:
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    # Build system prompt with user profile injected
    profile_line = f"\n{user_profile}" if user_profile else ""
    system_content = RAG_SYSTEM_PROMPT.format(
        current_date=current_date,
        user_profile=profile_line,
    )

    # Prepend fresh live tool data (preferred over static knowledge base)
    if live_context:
        system_content += (
            "\n\n=== LIVE DATA (fetched just now — prefer this over the knowledge "
            "base; cite these real names/prices) ===\n" + live_context + "\n"
        )

    # Append context from RAG
    if context:
        system_content += context

    # Append conversation summary if session is long
    if conversation_summary:
        system_content += SUMMARY_BLOCK.format(summary=conversation_summary)

    messages = [SystemMessage(content=system_content)]

    for msg in history:
        role    = msg.get("role", "")
        content = msg.get("content", "")
        if role == "user":
            messages.append(HumanMessage(content=content))
        elif role == "assistant":
            messages.append(AIMessage(content=content))

    messages.append(HumanMessage(content=query))
    return messages


# ── RAG Chain ─────────────────────────────────────────────────────────────────

class TravelRAGChain:
    def __init__(self):
        from backend.config import get_settings
        self._settings = get_settings()
        self._retriever = None

    def _get_retriever(self):
        if self._retriever is None:
            from backend.rag.retriever import get_retriever
            self._retriever = get_retriever()
        return self._retriever

    def _build_llm(self):
        from langchain_ollama import ChatOllama
        return ChatOllama(
            base_url=self._settings.ollama_base_url,
            model=self._settings.ollama_model,
            temperature=self._settings.llm_temperature,
            num_predict=self._settings.llm_max_tokens,
        )

    async def astream(
        self,
        query: str,
        history: Optional[list] = None,
        top_k: int = 5,
        city_hint: Optional[str] = None,
        session_id: Optional[str] = None,
        live_context: Optional[str] = None,
    ) -> AsyncIterator[str]:
        from datetime import datetime, timezone
        import traceback

        history = history or []
        current_date = datetime.now(timezone.utc).strftime("%A, %B %d, %Y")

        # ── Load user profile from SQLite (Phase 4) ────────────────────────────
        user_profile  = ""
        db_history    = []
        conv_summary  = None

        if session_id:
            try:
                from backend.memory.entity_memory import format_user_profile
                from backend.memory.session_store import get_session_store
                from backend.memory.summary_memory import get_context_for_llm

                store = await get_session_store()
                entities = await store.get_entities(session_id)
                user_profile = format_user_profile(entities)

                # Load history + summary from DB
                conv_summary, db_history = await get_context_for_llm(
                    session_id,
                    self._settings.ollama_base_url,
                    self._settings.ollama_model,
                )

                logger.debug(
                    "memory_loaded",
                    session_id=session_id,
                    profile_keys=list(entities.keys()),
                    history_len=len(db_history),
                    has_summary=bool(conv_summary),
                )
            except Exception as exc:
                logger.warning("memory_load_failed", error=str(exc))

        # Use DB history if available, otherwise use the passed-in history
        effective_history = db_history if db_history else history

        # ── Retrieval ──────────────────────────────────────────────────────────
        context      = ""
        error_detail = None

        try:
            retriever = self._get_retriever()
            retriever.ensure_index()

            result = await retriever.retrieve(query, top_k=top_k, city_hint=city_hint)
            context = _assemble_context(result.chunks)

            logger.info(
                "rag_chain_invoke",
                query=query[:60],
                used_rag=bool(context),
                chunks=len(result.chunks),
                city=result.detected_city,
                ms=result.latency_ms,
            )

        except FileNotFoundError as exc:
            error_detail = f"Index not found: {exc}"
            logger.warning("rag_index_missing", error=error_detail)

        except Exception as exc:
            error_detail = f"{type(exc).__name__}: {exc}"
            logger.error("rag_retrieval_error", error=error_detail,
                         tb=traceback.format_exc()[-500:])

        if error_detail and not live_context:
            yield (
                f"\n\n> ⚠️ RAG retrieval error: {error_detail}. "
                "Responding from general training knowledge.\n\n"
            )

        # ── Stream LLM response ────────────────────────────────────────────────
        messages = _build_messages(
            query=query,
            context=context,
            history=effective_history,
            current_date=current_date,
            user_profile=user_profile,
            conversation_summary=conv_summary,
            live_context=live_context,
        )

        llm = self._build_llm()

        try:
            async for chunk in llm.astream(messages):
                if chunk.content:
                    yield chunk.content
        except Exception as exc:
            logger.exception("llm_stream_error", error=str(exc))
            yield f"\n\n⚠️ Language model error: {exc}"

    async def ainvoke(
        self,
        query: str,
        history: Optional[list] = None,
        top_k: int = 5,
        session_id: Optional[str] = None,
    ) -> str:
        parts = []
        async for chunk in self.astream(query, history, top_k, session_id=session_id):
            parts.append(chunk)
        return "".join(parts)


# ── Singleton ─────────────────────────────────────────────────────────────────

_rag_chain: Optional[TravelRAGChain] = None


def get_rag_chain() -> TravelRAGChain:
    global _rag_chain
    if _rag_chain is None:
        _rag_chain = TravelRAGChain()
    return _rag_chain
"""
backend/agents/supervisor.py
------------------------------
LangGraph pipeline — n8n gateway data-gathering, then plan + validate.

    gather → orchestrator → dynamic_intel → planner (LLM) → validator → END

Why this shape?
  - `dynamic_intel` calls the n8n "Tool Orchestration Gateway"
    (`get_dynamic_travel_intel`), which fans out to flights/hotels/places/scraper/
    weather/FX and returns one consolidated JSON. When n8n is disabled/unreachable
    the same node falls back to running the in-process worker tools concurrently,
    so the pipeline is fully offline-capable.
  - Only the planner uses llama3.2; intel gathering never calls the LLM.
  - No self-correction loop — validate runs once and always approves.
  - The itinerary path uses LIVE data (no RAG); RAG stays in the chat concierge.

`dynamic_intel` fills the SAME state keys the old workers did
(places_data / food_data / lodging_data / flights_data / events_data / weather_data),
so the planner, validator, SSE contract and frontend are unchanged.

Contract preserved for callers:
  - `run_itinerary_pipeline(initial_state, log_queue)` signature is unchanged.
  - final_state keys used by the itinerary router are unchanged.
"""

import asyncio
from typing import Optional

import structlog

from backend.agents.state import (
    ItineraryState,
    STATUS_NEEDS_INFO,
)

logger = structlog.get_logger(__name__)


# ── Routing ───────────────────────────────────────────────────────────────────

def _route_after_gathering(state: ItineraryState) -> str:
    if state.get("status") == STATUS_NEEDS_INFO:
        return "needs_info"
    return "orchestrate"


# ── Graph builder ─────────────────────────────────────────────────────────────

def build_itinerary_graph():
    from langgraph.graph import END, StateGraph

    from backend.agents.preference_gatherer import preference_gatherer_node
    from backend.agents.orchestrator        import orchestrator_node
    from backend.agents.intel               import dynamic_intel_node
    from backend.agents.planner_agent        import planner_agent_node
    from backend.agents.validator            import validator_node

    graph = StateGraph(ItineraryState)

    graph.add_node("preference_gatherer", preference_gatherer_node)
    graph.add_node("orchestrator",        orchestrator_node)
    graph.add_node("dynamic_intel",       dynamic_intel_node)
    graph.add_node("planner_agent",       planner_agent_node)
    graph.add_node("validator",           validator_node)

    graph.set_entry_point("preference_gatherer")

    graph.add_conditional_edges(
        "preference_gatherer",
        _route_after_gathering,
        {"orchestrate": "orchestrator", "needs_info": END},
    )

    graph.add_edge("orchestrator",   "dynamic_intel")
    graph.add_edge("dynamic_intel",  "planner_agent")
    graph.add_edge("planner_agent",  "validator")
    graph.add_edge("validator",      END)

    return graph.compile()


# ── Singleton ─────────────────────────────────────────────────────────────────

_compiled_graph = None
_graph_lock     = asyncio.Lock()


async def get_graph():
    global _compiled_graph
    if _compiled_graph is None:
        async with _graph_lock:
            if _compiled_graph is None:
                _compiled_graph = build_itinerary_graph()
                logger.info("itinerary_graph_compiled")
    return _compiled_graph


# ── Pipeline runner ───────────────────────────────────────────────────────────

async def run_itinerary_pipeline(
    initial_state: ItineraryState,
    log_queue: Optional[asyncio.Queue] = None,
) -> ItineraryState:
    """
    Run the full pipeline, streaming agent_log entries to log_queue.
    Returns the final ItineraryState.
    """
    graph = await get_graph()
    last_log_len = 0
    final_state  = dict(initial_state)

    try:
        async for event in graph.astream(initial_state, stream_mode="values"):
            final_state = event

            if log_queue is not None:
                current_log = event.get("agent_log", [])
                for entry in current_log[last_log_len:]:
                    await log_queue.put({"type": "agent_log", "content": entry})
                last_log_len = len(current_log)

    except Exception as exc:
        logger.exception("pipeline_error", error=str(exc))
        final_state["error"]  = str(exc)
        final_state["status"] = "failed"
        if log_queue is not None:
            await log_queue.put({
                "type": "agent_log",
                "content": f"[Supervisor] Pipeline error: {exc}",
            })

    if log_queue is not None:
        await log_queue.put({"type": "done", "state": final_state})

    return final_state

"""
backend/agents/orchestrator.py
-------------------------------
Rule-based orchestrator node.

It sits between preference gathering and the parallel data workers. It does NOT
call the LLM — it just decides which workers are relevant and records the plan in
the agent log. The workers themselves run concurrently (fan-out) right after.

Flights only make sense when we know where the traveller is starting from, so the
orchestrator notes whether a `home_city` is present in the user's saved profile.
(The flights worker also self-skips when it is absent, so this is informational.)
"""

import structlog

from backend.agents.state import ItineraryState, STATUS_RETRIEVING, logline

logger = structlog.get_logger(__name__)


def orchestrator_node(state: ItineraryState) -> ItineraryState:
    agent    = "Orchestrator"
    dest     = state.get("destination", "the destination")
    entities = state.get("user_entities") or {}
    home     = entities.get("home_city")

    workers = ["places", "food", "lodging", "weather"]
    if home:
        workers.append(f"flights (from {home})")

    logger.info("orchestrator_dispatch", destination=dest, workers=workers, home_city=home)

    return {
        "status": STATUS_RETRIEVING,
        "agent_log": [
            logline(agent, f"gathering live data for {dest}"),
            logline(agent, f"dispatching {len(workers)} workers in parallel: {', '.join(workers)}"),
        ],
    }

"""
Async client for the n8n travel-intel webhook.

The caller is responsible for deciding whether to fall back when n8n is disabled
or unavailable; this module only reports those states with typed exceptions.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx
import structlog
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from backend.config import get_settings

if TYPE_CHECKING:
    from backend.agents.tool_schemas import TravelIntelParams

logger = structlog.get_logger(__name__)


class N8nError(Exception):
    """Base exception for n8n gateway failures."""


class N8nDisabledError(N8nError):
    """Raised when the n8n gateway is disabled or missing its webhook URL."""


class N8nUnavailableError(N8nError):
    """Raised when the n8n gateway cannot provide a usable response."""


async def call_travel_intel(params: "TravelIntelParams", *, settings=None) -> dict:
    """POST travel-intel parameters to n8n and return the response JSON object."""
    settings = settings or get_settings()
    url = settings.n8n_travel_webhook_url
    log = logger.bind(url=url, destination=params.destination)

    if not settings.n8n_enabled or not url:
        log.warning("n8n_disabled")
        raise N8nDisabledError("n8n gateway disabled or URL unset")

    payload = params.model_dump()

    try:
        async for attempt in AsyncRetrying(
            retry=retry_if_exception_type((httpx.TransportError, httpx.TimeoutException)),
            stop=stop_after_attempt(settings.n8n_max_retries),
            wait=wait_exponential(multiplier=1, min=2, max=10),
            reraise=True,
        ):
            with attempt:
                log.info("n8n_request_attempt", attempt=attempt.retry_state.attempt_number)
                async with httpx.AsyncClient(timeout=settings.n8n_timeout_s) as client:
                    resp = await client.post(url, json=payload)

                # Treat upstream 5xx responses like transport failures so tenacity retries them.
                if resp.status_code >= 500:
                    raise httpx.TransportError(f"n8n server error {resp.status_code}")

                if 400 <= resp.status_code < 500:
                    log.warning("n8n_request_rejected", status_code=resp.status_code)
                    raise N8nUnavailableError(f"n8n request rejected with status {resp.status_code}")

                resp.raise_for_status()
                data: Any = resp.json()
                if not isinstance(data, dict):
                    log.error("n8n_response_invalid", response_type=type(data).__name__)
                    raise N8nUnavailableError("n8n response JSON was not an object")

                log.info("n8n_request_success", status_code=resp.status_code)
                return data
    except (httpx.TransportError, httpx.TimeoutException) as exc:
        log.error("n8n_request_failed", error=str(exc))
        raise N8nUnavailableError("n8n gateway unavailable") from exc
    except ValueError as exc:
        log.error("n8n_response_invalid_json", error=str(exc))
        raise N8nUnavailableError("n8n response JSON was invalid") from exc

    log.error("n8n_request_failed", error="no response returned")
    raise N8nUnavailableError("n8n gateway unavailable")

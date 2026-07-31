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
    """POST travel-intel parameters to n8n and return the response JSON object.

    Legacy single-webhook entrypoint. For the modular design use `call_flow`.
    """
    settings = settings or get_settings()
    url = settings.n8n_travel_webhook_url
    if not settings.n8n_enabled or not url:
        logger.warning("n8n_disabled", url=url)
        raise N8nDisabledError("n8n gateway disabled or URL unset")
    return await _post_json(url, params.model_dump(), settings, label="travel_intel")


async def call_flow(flow: str, payload: dict, *, settings=None) -> dict:
    """
    Call one modular n8n flow by name (e.g. "get_places") and return its JSON.

    The flow URL is `{n8n_base_url}/{flow}`. Raises `N8nDisabledError` when n8n is
    off or no base URL is set, so the caller can fall back to the in-process tool.
    """
    settings = settings or get_settings()
    base = (settings.n8n_base_url or "").rstrip("/")
    if not settings.n8n_enabled or not base:
        raise N8nDisabledError("n8n gateway disabled or base URL unset")
    url = f"{base}/{flow.lstrip('/')}"
    return await _post_json(url, payload, settings, label=flow)


async def _post_json(url: str, payload: dict, settings, *, label: str) -> dict:
    """Shared POST with timeout, exponential backoff, and typed errors."""
    log = logger.bind(url=url, flow=label)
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

                # Treat upstream 5xx like transport failures so tenacity retries them.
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

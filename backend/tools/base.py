"""
backend/tools/base.py
──────────────────────
Shared infrastructure for all travel tools.

Every tool inherits BaseTravelTool and gets:
  • Async HTTP client (httpx) with configurable timeout and headers
  • Exponential-backoff retry via tenacity (3 attempts, 2–10s wait)
  • In-memory TTL caching via get_cache() with per-tool TTL
  • Structured ToolResult envelope (success + error path)
  • Geocoding helper (city name → lat/lng via Open-Meteo geocoding API)
  • Request deduplication — concurrent identical requests share one in-flight call
  • Structured logging with tool name, latency, cache hit/miss

Usage (in a tool subclass):
    result = await self._get(url, params={"key": "val"}, cache_key="mykey", ttl=1800)
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

logger = structlog.get_logger(__name__)

# ── Result envelope ───────────────────────────────────────────────────────────

@dataclass
class ToolResult:
    """Standard response envelope for every tool call."""
    ok: bool
    data: Any = None
    error: str | None = None
    source: str = ""
    cached: bool = False
    latency_ms: float = 0.0
    metadata: dict = field(default_factory=dict)

    @classmethod
    def success(cls, data: Any, source: str, cached: bool = False, latency_ms: float = 0.0, **meta) -> "ToolResult":
        return cls(ok=True, data=data, source=source, cached=cached, latency_ms=latency_ms, metadata=meta)

    @classmethod
    def failure(cls, error: str, source: str, latency_ms: float = 0.0) -> "ToolResult":
        return cls(ok=False, error=error, source=source, latency_ms=latency_ms)


# ── Custom exceptions ─────────────────────────────────────────────────────────

class ToolError(Exception):
    """Base exception for tool failures."""

class RateLimitError(ToolError):
    """HTTP 429 from an upstream API."""

class UpstreamError(ToolError):
    """Non-retryable upstream error (4xx other than 429)."""

class GeocodingError(ToolError):
    """City could not be geocoded."""


# ── Geocoding cache (process-level, city names don't change) ──────────────────

_geocode_cache: dict[str, tuple[float, float]] = {}
_geocode_lock = asyncio.Lock()

# City overrides for common travel destinations to avoid geocoding round-trips
_GEO_OVERRIDES: dict[str, tuple[float, float]] = {
    "tokyo":      (35.6895, 139.6917),
    "paris":      (48.8566,   2.3522),
    "london":     (51.5074,  -0.1278),
    "new york":   (40.7128, -74.0060),
    "rome":       (41.9028,  12.4964),
    "barcelona":  (41.3851,   2.1734),
    "dubai":      (25.2048,  55.2708),
    "singapore":  (1.3521,  103.8198),
    "sydney":    (-33.8688, 151.2093),
    "bangkok":   (13.7563, 100.5018),
    "nyc":        (40.7128, -74.0060),
    "new york city": (40.7128, -74.0060),
}


async def geocode_city(city: str) -> tuple[float, float]:
    """
    Return (latitude, longitude) for a city name.
    Uses hardcoded overrides first, then Open-Meteo geocoding API (free, no key).
    Raises GeocodingError if city cannot be resolved.
    """
    key = city.lower().strip()

    if key in _GEO_OVERRIDES:
        return _GEO_OVERRIDES[key]

    async with _geocode_lock:
        if key in _geocode_cache:
            return _geocode_cache[key]

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    "https://geocoding-api.open-meteo.com/v1/search",
                    params={"name": city, "count": 1, "language": "en", "format": "json"},
                )
                resp.raise_for_status()
                results = resp.json().get("results", [])
                if not results:
                    raise GeocodingError(f"City not found: {city!r}")

                lat = float(results[0]["latitude"])
                lng = float(results[0]["longitude"])
                _geocode_cache[key] = (lat, lng)
                return lat, lng

        except GeocodingError:
            raise
        except Exception as exc:
            raise GeocodingError(f"Geocoding failed for {city!r}: {exc}") from exc


# ── In-flight deduplication ───────────────────────────────────────────────────

class _InflightMap:
    """Ensures concurrent identical requests share one in-flight Future."""

    def __init__(self) -> None:
        self._map: dict[str, asyncio.Future] = {}
        self._lock = asyncio.Lock()

    async def get_or_create(self, key: str, coro_factory) -> Any:
        async with self._lock:
            if key in self._map:
                fut = self._map[key]
            else:
                fut = asyncio.get_event_loop().create_future()
                self._map[key] = fut

                async def _run():
                    try:
                        result = await coro_factory()
                        fut.set_result(result)
                    except Exception as exc:
                        fut.set_exception(exc)
                    finally:
                        async with self._lock:
                            self._map.pop(key, None)

                asyncio.ensure_future(_run())

        return await asyncio.shield(fut)


_inflight = _InflightMap()


# ── Base tool ─────────────────────────────────────────────────────────────────

class BaseTravelTool(ABC):
    """
    Abstract base for all travel data tools.

    Subclasses implement `_fetch()` and call `self._cached_fetch()` or
    `self._get()` for all HTTP requests.
    """

    #: Override in subclass
    tool_name: str = "base"
    source_name: str = "unknown"
    default_ttl: int = 3600  # seconds

    def __init__(self) -> None:
        self._log = structlog.get_logger(__name__).bind(tool=self.tool_name)

    # ── HTTP helpers ──────────────────────────────────────────────────────────

    async def _get(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        timeout: float = 15.0,
    ) -> dict:
        """
        Async GET with automatic retry on 5xx and connection errors.
        Raises ToolError on non-retryable failures.
        """
        async for attempt in AsyncRetrying(
            retry=retry_if_exception_type((httpx.TransportError, httpx.TimeoutException)),
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=1, min=2, max=10),
            reraise=True,
        ):
            with attempt:
                async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                    resp = await client.get(url, params=params, headers=headers or {})

                    if resp.status_code == 429:
                        raise RateLimitError(f"{self.tool_name}: rate limited by {url}")
                    if resp.status_code == 401:
                        raise UpstreamError(f"{self.tool_name}: unauthorised — check API key")
                    if resp.status_code == 404:
                        raise UpstreamError(f"{self.tool_name}: resource not found at {url}")
                    if resp.status_code >= 500:
                        raise httpx.TransportError(f"Server error {resp.status_code}")

                    resp.raise_for_status()
                    return resp.json()

    async def _cached_get(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        cache_key: str | None = None,
        ttl: int | None = None,
        timeout: float = 15.0,
    ) -> tuple[Any, bool]:
        """
        Cached GET. Returns (data, cache_hit).
        Uses deduplication for concurrent identical requests.
        """
        from backend.cache.ttl_cache import get_cache

        _ttl = ttl if ttl is not None else self.default_ttl
        _key = cache_key or self._make_key(url, params)

        cache = await get_cache()
        cached = await cache.get(_key)
        if cached is not None:
            self._log.debug("cache_hit", key=_key)
            return cached, True

        async def _fetch():
            return await self._get(url, params=params, headers=headers, timeout=timeout)

        data = await _inflight.get_or_create(_key, _fetch)
        await cache.set(_key, data, ttl=_ttl)
        return data, False

    @staticmethod
    def _make_key(*args) -> str:
        """Deterministic cache key from URL + params."""
        raw = str(args)
        return hashlib.sha256(raw.encode()).hexdigest()[:24]

    # ── Subclass interface ────────────────────────────────────────────────────

    @abstractmethod
    async def run(self, **kwargs) -> ToolResult:
        """Execute the tool and return a ToolResult."""
        ...

    # ── Timed wrapper ─────────────────────────────────────────────────────────

    async def execute(self, **kwargs) -> ToolResult:
        """Call run() with timing and error handling."""
        t0 = time.perf_counter()
        try:
            result = await self.run(**kwargs)
            result.latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            self._log.info(
                "tool_complete",
                ok=result.ok,
                cached=result.cached,
                latency_ms=result.latency_ms,
            )
            return result
        except RateLimitError as exc:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            self._log.warning("tool_rate_limited", error=str(exc))
            return ToolResult.failure(f"Rate limit reached — try again shortly", self.source_name, ms)
        except UpstreamError as exc:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            self._log.error("tool_upstream_error", error=str(exc))
            return ToolResult.failure(str(exc), self.source_name, ms)
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            self._log.exception("tool_error", error=str(exc))
            return ToolResult.failure(f"Unexpected error: {exc}", self.source_name, ms)
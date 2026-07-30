"""
backend/cache/ttl_cache.py
──────────────────────────
Lightweight in-memory TTL cache used throughout the app.

Previously this was a Redis + in-memory hybrid. For a single-process,
local-first app the extra Redis dependency added a moving part and a
failure mode without a real benefit, so it was removed. The public
interface (`get_cache`, `TravelCache`, `cached`) is unchanged, so every
caller keeps working.

Usage:
    cache = await get_cache()
    await cache.set("weather:Tokyo", data, ttl=1800)
    data = await cache.get("weather:Tokyo")   # None on miss
    await cache.invalidate_prefix("weather:")

Key conventions used by tools:
    weather:{city}:{date}
    currency:{from}:{to}
    events:{city}:{date}
    distance:{from_hash}:{to_hash}:{mode}
"""

from __future__ import annotations

import asyncio
import functools
import time
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


class TravelCache:
    """Async-safe dict cache with per-key TTL. Single-process, in-memory."""

    def __init__(self) -> None:
        self._store: dict[str, tuple[Any, float]] = {}  # key → (value, expires_at)
        self._lock = asyncio.Lock()

    async def get(self, key: str) -> Any | None:
        async with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            value, expires_at = entry
            if time.monotonic() > expires_at:
                del self._store[key]
                return None
            logger.debug("cache_hit", key=key)
            return value

    async def set(self, key: str, value: Any, ttl: int = 3600) -> None:
        async with self._lock:
            self._store[key] = (value, time.monotonic() + ttl)
        logger.debug("cache_set", key=key, ttl=ttl)

    async def delete(self, key: str) -> None:
        async with self._lock:
            self._store.pop(key, None)

    async def invalidate_prefix(self, prefix: str) -> int:
        async with self._lock:
            keys = [k for k in self._store if k.startswith(prefix)]
            for k in keys:
                del self._store[k]
        logger.info("cache_invalidated", prefix=prefix, keys_removed=len(keys))
        return len(keys)


# ── Singleton ─────────────────────────────────────────────────────────────────

_cache_instance: TravelCache | None = None


async def get_cache() -> TravelCache:
    """Return the process-wide cache singleton."""
    global _cache_instance
    if _cache_instance is None:
        _cache_instance = TravelCache()
        logger.info("cache_backend", backend="in-memory")
    return _cache_instance


# ── Decorator helper ──────────────────────────────────────────────────────────

def cached(key_template: str, ttl: int = 3600):
    """
    Async function decorator for tool methods.

    Example:
        @cached("weather:{city}:{date}", ttl=1800)
        async def fetch_weather(city: str, date: str) -> dict: ...
    """

    def decorator(func):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            try:
                key = key_template.format(**kwargs)
            except KeyError:
                return await func(*args, **kwargs)

            cache = await get_cache()
            hit = await cache.get(key)
            if hit is not None:
                return hit

            result = await func(*args, **kwargs)
            await cache.set(key, result, ttl=ttl)
            return result

        return wrapper

    return decorator

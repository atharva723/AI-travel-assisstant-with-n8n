"""In-memory TTL cache — get/set, miss, and expiry."""

import asyncio

from backend.cache.ttl_cache import TravelCache, get_cache


async def test_set_then_get_roundtrip():
    cache = TravelCache()
    await cache.set("k", {"v": 1}, ttl=60)
    assert await cache.get("k") == {"v": 1}


async def test_missing_key_returns_none():
    cache = TravelCache()
    assert await cache.get("nope") is None


async def test_entry_expires():
    cache = TravelCache()
    await cache.set("k", "v", ttl=0)  # already expired
    await asyncio.sleep(0.01)
    assert await cache.get("k") is None


async def test_invalidate_prefix():
    cache = TravelCache()
    await cache.set("weather:tokyo", 1, ttl=60)
    await cache.set("weather:paris", 2, ttl=60)
    await cache.set("currency:usd", 3, ttl=60)
    removed = await cache.invalidate_prefix("weather:")
    assert removed == 2
    assert await cache.get("currency:usd") == 3


async def test_get_cache_is_singleton():
    assert await get_cache() is await get_cache()

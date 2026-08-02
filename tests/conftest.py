"""
Shared test fixtures.

The n8n flow results are cached in a process-wide in-memory TTL cache
(backend/cache/ttl_cache.py). Clear it before every test so cached data from
one test can never leak into another (which would mask fallbacks or make a
domain's reported source non-deterministic).
"""

import pytest_asyncio


@pytest_asyncio.fixture(autouse=True)
async def _clear_intel_cache():
    from backend.cache.ttl_cache import get_cache
    cache = await get_cache()
    await cache.invalidate_prefix("intel:")
    yield

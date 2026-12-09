"""The same atomicity claims, against a REAL Redis. fakeredis re-implements the commands; a real server is the reference.

Runs in CI (a Redis service container, REDIS_URL set) and locally when REDIS_URL points at a running Redis. Otherwise skipped.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from api.ratelimit import Budget, RateLimiter

pytestmark = pytest.mark.redis_integration


@pytest_asyncio.fixture
async def real_redis():
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL is not set")
    r = Redis.from_url(url)
    try:
        await r.ping()
    except Exception:
        pytest.skip("no Redis answers at REDIS_URL")
    yield r
    await r.aclose()


async def test_real_redis_limiter_race(real_redis):
    key = f"it-{uuid.uuid4().hex}"   # a fresh key per run, so reruns and parallel jobs do not collide
    rl = RateLimiter(real_redis, limit=30, window_s=30)
    results = await asyncio.gather(*(rl.hit(key) for _ in range(60)))
    assert sum(r.allowed for r in results) == 30
    ttl = await real_redis.ttl(f"rl:{key}")
    assert 0 < ttl <= 30
    await real_redis.delete(f"rl:{key}")


async def test_real_redis_budget_race(real_redis):
    key = f"it-{uuid.uuid4().hex}"
    budget = Budget(real_redis, daily_usd=1.0)
    ok = await asyncio.gather(*(budget.reserve(key, 0.1) for _ in range(25)))
    assert sum(ok) == 10
    assert await budget.spent_micro(key) == 1_000_000
    await real_redis.delete(budget._key(key))

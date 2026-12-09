"""Per-key request limit and daily money budget, both in Redis so every API replica shares them.

REQUEST LIMIT (fixed window)
    MULTI
      INCR   rl:<key>            count this request
      EXPIRE rl:<key> <window> NX   start the window clock ONLY if the key has none yet
      TTL    rl:<key>            seconds left, for the Retry-After header
    EXEC
  INCR and EXPIRE run in one transaction. Two separate calls would leave a counter with no expiry when the process
  dies between them: that key would block the client forever. `NX` matters just as much: a plain EXPIRE on every
  request would push the deadline forward each time, so a client sending steadily would never see the window reset.
  Known trade-off of a fixed window: up to 2x the limit can pass around a window boundary. A sliding window or token
  bucket (a Lua script) fixes that at the price of more code. For a 30/min abuse limit the simple form is enough.

DAILY BUDGET (micro-USD, integers)
  Redis counts integers exactly, floats drift. 1 USD = 1_000_000 micro-USD.
  Before a model call: INCRBY the worst-case cost. If the new total is over the limit, DECRBY it back and refuse.
  After the call: add (real cost - reserved). The reservation closes the race where 50 concurrent requests all
  see "budget left" and all spend it. Money, not tokens: the backup model has other prices than the primary one.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from redis.asyncio import Redis

MICRO = 1_000_000


def to_micro(usd: float) -> int:
    return int(round(usd * MICRO))


@dataclass(frozen=True)
class LimitResult:
    allowed: bool
    limit: int
    remaining: int
    retry_after_s: int


class RateLimiter:
    def __init__(self, redis: Redis, limit: int, window_s: int):
        self.redis, self.limit, self.window_s = redis, limit, window_s

    async def hit(self, key_id: str) -> LimitResult:
        key = f"rl:{key_id}"
        async with self.redis.pipeline(transaction=True) as pipe:  # transaction=True wraps the commands in MULTI/EXEC
            pipe.incr(key)
            pipe.expire(key, self.window_s, nx=True)
            pipe.ttl(key)
            count, _, ttl = await pipe.execute()
        retry = max(int(ttl), 1) if ttl and ttl > 0 else self.window_s
        return LimitResult(count <= self.limit, self.limit, max(self.limit - count, 0), retry)


def seconds_until_utc_midnight(now: dt.datetime | None = None) -> int:
    now = now or dt.datetime.now(dt.timezone.utc)
    tomorrow = (now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(int((tomorrow - now).total_seconds()), 1)


class Budget:
    def __init__(self, redis: Redis, daily_usd: float):
        self.redis, self.daily_micro = redis, to_micro(daily_usd)

    @staticmethod
    def _key(key_id: str) -> str:
        return f"budget:{key_id}:{dt.datetime.now(dt.timezone.utc):%Y%m%d}"

    async def reserve(self, key_id: str, usd: float) -> bool:
        """Try to set aside `usd`. False means the day's budget would be exceeded and nothing was reserved."""
        key, amount = self._key(key_id), to_micro(usd)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.incrby(key, amount)
            pipe.expire(key, 2 * 86400, nx=True)  # the day key cleans itself up
            total, _ = await pipe.execute()
        if total > self.daily_micro:
            await self.redis.decrby(key, amount)
            return False
        return True

    async def settle(self, key_id: str, reserved_usd: float, actual_usd: float) -> int:
        """Replace the reservation with the real cost. Returns the day's spend so far in micro-USD."""
        return int(await self.redis.incrby(self._key(key_id), to_micro(actual_usd) - to_micro(reserved_usd)))

    async def spent_micro(self, key_id: str) -> int:
        return int(await self.redis.get(self._key(key_id)) or 0)

    async def remaining_usd(self, key_id: str) -> float:
        return max(self.daily_micro - await self.spent_micro(key_id), 0) / MICRO


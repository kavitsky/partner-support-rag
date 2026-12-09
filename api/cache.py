"""Response cache in Redis, with a key that holds EVERYTHING the answer depends on, and a single-flight lock.

THE KEY
  sha256 of canonical JSON of: endpoint, normalized question, doc_set filter, model, prompt version, retrieval settings
  hash, output schema version, corpus hash. A key made only of the question text keeps serving the old answer after
  someone edits the prompt or re-ingests the docs: the classic mistake. Here a change in any of these is a new key, so the
  old entries are simply never read again (and expire by TTL).
  The question is normalized AFTER PII masking, so raw phone numbers and tax ids never become part of a Redis key.

WHAT IS STORED
  Only successful, complete, non-degraded answers. Errors, provider outages, fallbacks and guardrail blocks are never
  stored: caching "try again later" for an hour would turn a 30-second outage into a one-hour one.

SINGLE FLIGHT
  When a client loops the same question, the first request takes a short lock (SET NX EX) and calls the model; the
  others wait for its result instead of paying for the same answer N times (the "cache stampede").
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import unicodedata
import uuid
from collections.abc import Awaitable, Callable

from redis.asyncio import Redis

from obs import metrics

SCHEMA_VERSION = "answer-v1"  # bump when the stored/returned answer shape changes


def normalize_query(q: str) -> str:
    """NFKC, lower-case (casefold), whitespace collapsed. 'Rate  LIMITS?' and 'rate limits?' are one question."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", q)).strip().casefold()


def make_key(endpoint: str, question: str, doc_set: str | None, fingerprint: dict) -> str:
    material = {
        "endpoint": endpoint,
        "q": normalize_query(question),
        "doc_set": doc_set,
        "schema": SCHEMA_VERSION,
        **fingerprint,  # model, prompt_version, retrieval (hash), corpus (hash)
    }
    blob = json.dumps(material, sort_keys=True, ensure_ascii=False)
    return "cache:" + hashlib.sha256(blob.encode()).hexdigest()


class ResponseCache:
    # A second copy of every stored answer lives much longer. It is read ONLY when the model provider is down, so the
    # user gets an old but real answer (marked degraded) instead of an error. The normal path never reads it.
    STALE_TTL_S = 86400

    def __init__(self, redis: Redis, ttl_s: int, wait_s: float, poll_s: float = 0.05):
        self.redis, self.ttl_s, self.wait_s, self.poll_s = redis, ttl_s, wait_s, poll_s

    async def get_stale(self, key: str) -> dict | None:
        raw = await self.redis.get("stale:" + key)
        return json.loads(raw) if raw else None

    async def get(self, key: str) -> dict | None:
        raw = await self.redis.get(key)
        return json.loads(raw) if raw else None

    async def get_or_compute(
        self, key: str, compute: Callable[[], Awaitable[tuple[dict, bool]]]
    ) -> tuple[dict, str]:
        """Return (result, source). source: hit, wait_hit (another request filled it), miss (we computed it).

        `compute` returns (result, cacheable). Only cacheable results are stored.
        """
        hit = await self.get(key)
        if hit is not None:
            metrics.CACHE.labels("hit").inc()
            return hit, "hit"

        lock_key, token = key + ":lock", uuid.uuid4().hex
        # Lock lifetime is a safety net: if this process dies mid-call the lock frees itself, nobody waits forever.
        got_lock = await self.redis.set(lock_key, token, nx=True, ex=max(int(self.wait_s), 1) + 5)
        if not got_lock:
            deadline = asyncio.get_running_loop().time() + self.wait_s
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(self.poll_s)
                hit = await self.get(key)
                if hit is not None:
                    metrics.CACHE.labels("wait_hit").inc()
                    return hit, "wait_hit"
                if not await self.redis.exists(lock_key):
                    break  # the first request finished without storing (an error): do the work ourselves
        try:
            metrics.CACHE.labels("miss").inc()
            result, cacheable = await compute()
            if cacheable:
                body = json.dumps(result, ensure_ascii=False)
                await self.redis.set(key, body, ex=self.ttl_s)
                await self.redis.set("stale:" + key, body, ex=self.STALE_TTL_S)
            return result, "miss"
        finally:
            # Release only our own lock: after expiry another request may hold it, and deleting that one would
            # let a third request in. Compare-and-delete needs a transaction; a stale lock only costs one extra call.
            if got_lock and (await self.redis.get(lock_key)) == token.encode():
                await self.redis.delete(lock_key)

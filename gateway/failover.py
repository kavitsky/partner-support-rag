"""Failover: retry once, then the backup model, then an honest "unavailable". Never an unhandled 500.

           +--> primary (retry once on timeout / 429 / 5xx / connection error)
  request -+--> backup model, ideally another provider (unless its breaker is open)
           +--> ProviderUnavailable -> the API answers with a stale cached answer (marked degraded) or 503 + Retry-After

Circuit breaker, one per model: after `threshold` failures in a row the model is skipped for `cooldown_s`. Without it a
dead provider is hit by every request, each waiting for its own timeout, which turns an outage into a pile-up.
After the cooldown one call is let through (half-open); success closes the breaker, failure re-opens it.
The breaker lives in this process's memory: each replica learns about an outage by itself within a few calls.

What is NOT retried: ModelRejected (401, 400, 403, unknown model). Those fail the same way on every attempt and usually
mean a setup problem; moving them to the backup would hide it.

Streaming: if the primary fails after some tokens were already sent to the client, switching models would repeat the
text. The caller gets RESET through on_token and must discard what it has shown so far (the SSE route sends a `reset`
event).
"""

from __future__ import annotations

import asyncio
import inspect
import random
import time
from collections.abc import Callable

from agent.model import Reply
from gateway.errors import ProviderUnavailable
from gateway.models import ModelClient, TokenSink
from obs import metrics
from rag.llm import Completion

RESET = "\x00reset"  # sent through on_token when a half-streamed answer must be thrown away


class Breaker:
    def __init__(self, threshold: int = 3, cooldown_s: float = 30.0, clock: Callable[[], float] = time.monotonic):
        self.threshold, self.cooldown_s, self.clock = threshold, cooldown_s, clock
        self.failures = 0
        self.opened_at: float | None = None

    def allow(self) -> bool:
        if self.opened_at is None:
            return True
        return self.clock() - self.opened_at >= self.cooldown_s  # half-open: let one call through

    @property
    def is_open(self) -> bool:
        return self.opened_at is not None and not self.allow()

    def success(self) -> None:
        self.failures, self.opened_at = 0, None

    def failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = self.clock()


class FailoverClient:
    """Same two methods as ModelClient (complete_json, chat), so everything above treats it as "a model"."""

    def __init__(
        self, primary: ModelClient, backup: ModelClient | None = None, retries: int = 1,
        breaker_threshold: int = 3, breaker_cooldown_s: float = 30.0,
        sleep=asyncio.sleep, clock: Callable[[], float] = time.monotonic,
    ):
        self.primary, self.backup, self.retries, self.sleep = primary, backup, retries, sleep
        self.breakers = {
            m.model: Breaker(breaker_threshold, breaker_cooldown_s, clock) for m in (primary, backup) if m is not None
        }

    @property
    def model(self) -> str:
        return self.primary.model

    async def complete_json(self, messages, schema, schema_name) -> Completion:
        return await self._run(lambda m, _sink: m.complete_json(messages, schema, schema_name), None)

    async def chat(self, messages, specs, on_token: TokenSink | None = None) -> Reply:
        return await self._run(lambda m, sink: m.chat(messages, specs, on_token=sink), on_token)

    async def _run(self, call, on_token):
        order = [m for m in (self.primary, self.backup) if m is not None]
        last: ProviderUnavailable | None = None
        for index, client in enumerate(order):
            breaker = self.breakers[client.model]
            metrics.BREAKER_OPEN.labels(client.model).set(1 if breaker.is_open else 0)
            if not breaker.allow():
                last = last or ProviderUnavailable("circuit_open", f"circuit open for {client.model}")
                continue
            emitted = {"n": 0}

            async def sink(text, _emitted=emitted):
                _emitted["n"] += 1
                if on_token is not None:
                    maybe = on_token(text)
                    if inspect.isawaitable(maybe):
                        await maybe

            for attempt in range(1 + self.retries):
                try:
                    result = await call(client, sink if on_token is not None else None)
                except ProviderUnavailable as e:
                    last = e
                    breaker.failure()
                    metrics.PROVIDER_CALLS.labels(client.model, e.kind).inc()
                    metrics.PROVIDER_ERRORS.labels(client.model, e.kind).inc()
                    metrics.BREAKER_OPEN.labels(client.model).set(1 if breaker.is_open else 0)
                    if attempt < self.retries and not breaker.is_open:
                        await self.sleep(min(0.5 * 2**attempt, 4) + random.random() * 0.2)  # backoff with jitter
                        continue
                    break
                else:
                    breaker.success()
                    metrics.BREAKER_OPEN.labels(client.model).set(0)
                    metrics.PROVIDER_CALLS.labels(client.model, "ok").inc()
                    if index > 0:
                        metrics.FAILOVER.labels(self.primary.model, client.model, last.kind if last else "unknown").inc()
                    return result
            if emitted["n"] and on_token is not None:
                maybe = on_token(RESET)
                if inspect.isawaitable(maybe):
                    await maybe
        metrics.FAILOVER.labels(self.primary.model, "degrade", last.kind if last else "unknown").inc()
        raise last or ProviderUnavailable("connection", "no model configured")

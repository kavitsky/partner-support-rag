"""One async client for one model: JSON-schema completions for the RAG and streamed chat with tools for the agent.

Why one class and not two: the key, the base URL, the timeout and the price live in one place, and the failover layer
(gateway/failover.py) can treat "a model" as one object with two methods.

The AsyncOpenAI client is created ONCE, in the FastAPI lifespan (api/main.py), and shared by every request. A new
client per request would open a new connection pool per request. A sync client inside `async def` would block the
whole event loop: with 20 clients at once the server would answer them one by one.
"""

from __future__ import annotations

import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import openai

from agent.model import MAX_OUTPUT_TOKENS, Reply, ToolCall
from gateway.errors import ProviderUnavailable, classify
from rag.llm import Completion

TokenSink = Callable[[str], Awaitable[None] | None]


@dataclass(frozen=True)
class ModelTarget:
    name: str          # OpenRouter model id, e.g. "openai/gpt-4o-mini"
    price_in: float    # USD per 1M input tokens (list price)
    price_out: float   # USD per 1M output tokens

    def usd(self, tokens_in: int, tokens_out: int) -> float:
        return (tokens_in * self.price_in + tokens_out * self.price_out) / 1_000_000


def make_async_client(base_url: str, api_key: str, timeout_s: float) -> openai.AsyncOpenAI:
    # max_retries=0: retries are decided in ONE place (gateway/failover.py), otherwise they multiply.
    return openai.AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=timeout_s, max_retries=0)


# FAULTS for the model provider (the block 3 FAULTS flag covers tools; see agent/faults.py). Read on every call, so a
# test or a demo can flip it without restarting. "_all" breaks the backup too, to show the honest degrade.
#   FAULTS=provider_503            primary model answers 503
#   FAULTS=provider_timeout        primary model times out
#   FAULTS=provider_429            primary model rate-limits us
#   FAULTS=provider_503_all        every model is down
PROVIDER_FAULTS = {"provider_503": "server_error", "provider_timeout": "timeout", "provider_429": "rate_limited"}


def injected_fault(role: str) -> str | None:
    """The error kind to raise for this model role, or None. role is "primary" or "backup"."""
    flag = os.environ.get("FAULTS", "").strip()
    everywhere = flag.endswith("_all")
    base = flag[: -len("_all")] if everywhere else flag
    if base in PROVIDER_FAULTS and (everywhere or role == "primary"):
        return PROVIDER_FAULTS[base]
    return None


class ModelClient:
    def __init__(self, client: openai.AsyncOpenAI, target: ModelTarget, temperature: float = 0.0, role: str = "primary"):
        self.client = client
        self.target = target
        self.temperature = temperature
        self.role = role

    def _check_fault(self) -> None:
        kind = injected_fault(self.role)
        if kind:
            raise ProviderUnavailable(kind, f"FAULTS injected {kind}")

    @property
    def model(self) -> str:
        return self.target.name

    async def complete_json(self, messages: list[dict], schema: dict, schema_name: str) -> Completion:
        """Strict JSON-schema output (block 2 answer). Not streamed: a half-written JSON object is not usable."""
        self._check_fault()
        start = time.perf_counter()
        try:
            r = await self.client.chat.completions.create(
                model=self.target.name,
                messages=messages,
                temperature=self.temperature,
                response_format={"type": "json_schema", "json_schema": {"name": schema_name, "strict": True, "schema": schema}},
                extra_body={"provider": {"require_parameters": True}},
            )
        except openai.OpenAIError as e:
            raise classify(e) from e
        if not r.choices:
            raise ProviderUnavailable("server_error", "empty choices")  # same as block 2: an empty reply is retried
        usage = r.usage
        tin, tout = (usage.prompt_tokens, usage.completion_tokens) if usage else (0, 0)
        return Completion(
            r.choices[0].message.content or "", tin, tout, round(time.perf_counter() - start, 3),
            model=self.target.name, usd=self.target.usd(tin, tout),
        )

    async def chat(self, messages: list[dict], specs: list[dict], on_token: TokenSink | None = None) -> Reply:
        """Streamed chat with tools (block 3 agent). Content tokens go to on_token as they arrive.

        Tool-call arguments arrive in pieces, keyed by index; they are glued together and returned whole, because a
        tool must never run on half-written JSON.
        """
        self._check_fault()
        start = time.perf_counter()
        first: float | None = None
        parts: list[str] = []
        calls: dict[int, dict] = {}
        usage = None
        try:
            stream = await self.client.chat.completions.create(
                model=self.target.name,
                messages=messages,
                temperature=self.temperature,
                max_tokens=MAX_OUTPUT_TOKENS,
                stream=True,
                stream_options={"include_usage": True},
                **({"tools": specs} if specs else {}),
            )
            async for chunk in stream:
                if getattr(chunk, "usage", None):
                    usage = chunk.usage
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta.content:
                    if first is None:
                        first = round(time.perf_counter() - start, 3)
                    parts.append(delta.content)
                    if on_token is not None:
                        maybe = on_token(delta.content)
                        if maybe is not None:
                            await maybe
                for tc in delta.tool_calls or []:
                    slot = calls.setdefault(tc.index, {"id": "", "name": "", "args": ""})
                    slot["id"] = tc.id or slot["id"]
                    if tc.function:
                        slot["name"] += tc.function.name or ""
                        slot["args"] += tc.function.arguments or ""
        except openai.OpenAIError as e:
            raise classify(e) from e
        tin, tout = (usage.prompt_tokens, usage.completion_tokens) if usage else (0, 0)
        return Reply(
            "".join(parts) or None,
            [ToolCall(c["id"], c["name"], c["args"]) for _, c in sorted(calls.items())],
            tin, tout, False,
            model=self.target.name, usd=self.target.usd(tin, tout), first_token_s=first,
        )

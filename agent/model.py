"""One model call with tools. Retry matches rag/llm.py. The cache is for make run, not for a graded run."""

from __future__ import annotations

import hashlib
import json
import os
import random
import time
from dataclasses import dataclass, field
from pathlib import Path

import openai
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / ".cache" / "agent"
# A short cited answer. Tool calls are small; the final text needs room for a few passages' worth of prose.
MAX_OUTPUT_TOKENS = 800

load_dotenv(ROOT / ".env")


class ModelUnavailable(Exception):
    """The provider timed out, disconnected, or returned 429 or 5xx after the retries in rag/llm.py."""


class ModelRejected(Exception):
    """The provider refused the request itself: wrong key (401), bad request (400), no access (403), unknown model.

    Retrying cannot help, so this is not retried and not called "unavailable". The message holds the error type
    and status code only, never the response body.
    """


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class Reply:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    cached: bool = False
    # Block 4 (gateway): set by the async client. usd is None for the sync model, so the loop prices it from config.
    model: str = ""
    usd: float | None = None
    first_token_s: float | None = None  # time to the first streamed content token, for the TTFT benchmark


def cache_key(model: str, temperature: float, messages, prompt_version: str, tools) -> str:
    """Fingerprint of this call. The tool spec is included because it is not inside the messages.

    The model id is in the key. The weights are not, same hole as the ticket extractor: a silent swap under the
    same id still matches. A graded run turns the cache off instead of trusting the id.
    """
    blob = json.dumps([model, temperature, messages, prompt_version, tools], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


def assistant_message(reply: Reply) -> dict:
    """The model's reply in the shape the API expects back on the next call."""
    msg = {"role": "assistant", "content": reply.content or ""}
    if reply.tool_calls:
        msg["tool_calls"] = [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
            for c in reply.tool_calls
        ]
    return msg


def _reply_from_json(data: dict, cached: bool) -> Reply:
    calls = [ToolCall(c["id"], c["name"], c["arguments"]) for c in data.get("tool_calls") or []]
    return Reply(data.get("content"), calls, data.get("tokens_in", 0), data.get("tokens_out", 0), cached)


def _reply_to_json(reply: Reply) -> dict:
    return {
        "content": reply.content,
        "tool_calls": [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in reply.tool_calls],
        "tokens_in": reply.tokens_in,
        "tokens_out": reply.tokens_out,
    }


class AgentModel:
    def __init__(self, cfg: dict, use_cache: bool = True):
        agent_cfg = cfg["agent"]
        openrouter = cfg["openrouter"]
        self.model = agent_cfg["model"]
        self.temperature = agent_cfg["temperature"]
        self.prices = (agent_cfg["price_input"], agent_cfg["price_output"])
        self.prompt_version = agent_cfg["prompt_version"]
        self.use_cache = use_cache
        self.max_retries = openrouter["max_retries"]
        key = os.getenv(openrouter["api_key_env"])
        if not key:
            raise ModelUnavailable(f"{openrouter['api_key_env']} is not set: copy .env.example to .env and add your key")
        # max_retries=0 on the client: this class retries, so the SDK must not retry as well.
        self._client = openai.OpenAI(
            base_url=openrouter["base_url"], api_key=key, timeout=openrouter["timeout_s"], max_retries=0,
        )

    def chat(self, messages: list[dict], specs: list[dict]) -> Reply:
        path = CACHE_DIR / f"{cache_key(self.model, self.temperature, messages, self.prompt_version, specs)}.json"
        # A graded run passes use_cache=False and must neither read nor write. make run leaves this True.
        if self.use_cache and path.exists():
            return _reply_from_json(json.loads(path.read_text(encoding="utf-8")), cached=True)
        reply = self._complete(messages, specs)
        if self.use_cache:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(_reply_to_json(reply), ensure_ascii=False), encoding="utf-8")
        return reply

    def _complete(self, messages: list[dict], specs: list[dict]) -> Reply:
        """Same exceptions and backoff as rag/llm.py. No JSON schema here: a tool call is a different response shape."""
        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                r = self._client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    temperature=self.temperature,
                    max_tokens=MAX_OUTPUT_TOKENS,
                    **({"tools": specs} if specs else {}),
                )
                if not r.choices:
                    raise ModelUnavailable("empty choices")
                message = r.choices[0].message
                calls = [ToolCall(c.id, c.function.name, c.function.arguments) for c in (message.tool_calls or [])]
                usage = r.usage
                return Reply(
                    message.content,
                    calls,
                    usage.prompt_tokens if usage else 0,
                    usage.completion_tokens if usage else 0,
                    False,
                )
            except (openai.APITimeoutError, openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError, ModelUnavailable) as e:
                last = e
                if attempt == self.max_retries:
                    break
                time.sleep(min(2**attempt, 20) + random.random())
            except openai.OpenAIError as e:
                # Everything else from the SDK (401, 400, 403, 404, 422) fails the same way every time.
                status = getattr(e, "status_code", None)
                raise ModelRejected(f"{type(e).__name__}" + (f" (HTTP {status})" if status else "")) from e
        raise ModelUnavailable(f"{type(last).__name__}: {last}")

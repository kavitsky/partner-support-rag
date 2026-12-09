"""Everything the app builds ONCE at startup and shares between requests.

Built in the FastAPI lifespan (api/main.py), stored on app.state, handed out by dependencies (api/deps.py). Tests build
their own Resources with fakes and pass them to create_app, so no test starts a model, an index or a Redis server.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from redis.asyncio import Redis

from agent.prompts import load_descriptions, load_system, tool_specs
from agent.schemas import ARG_MODELS
from agent.tools import search_docs
from api.approvals import ApprovalStore
from api.cache import ResponseCache
from api.jobs import JobStore
from api.ratelimit import Budget, RateLimiter
from api.settings import Settings
from guardrails import injection
from obs import metrics
from obs.trace import TraceSink
from rag.answer import RAG

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Toolbox:
    """What the agent loop needs besides a model: tool specs, the system prompt, limits, and the tools themselves."""

    specs: list[dict]
    system: str
    limits: dict
    prices: tuple[float, float]
    tool_timeout_s: float
    max_searches: int
    # Builds the tool functions for ONE request. They close over that request's trace and its drop list.
    make_tools: Callable[[dict], dict[str, Callable]]


@dataclass
class Resources:
    settings: Settings
    cfg: dict
    redis: Redis
    retriever: object              # rag.search.Retriever or a test fake with search_timed(...)
    rag: RAG
    answer_model: object           # FailoverClient or a fake: complete_json(...)
    agent_model: object            # FailoverClient or a fake: chat(...)
    toolbox: Toolbox
    cache: ResponseCache
    limiter: RateLimiter
    budget: Budget
    jobs: JobStore
    approvals: ApprovalStore
    sink: TraceSink
    fingerprint: dict
    tasks: set = field(default_factory=set)       # running background jobs, so shutdown can cancel them
    closers: list = field(default_factory=list)   # async callables run at shutdown (MCP client, HTTP client)


def corpus_hash(cfg: dict, settings: Settings) -> str:
    """Identity of what the index was built from: the pinned manifest (URLs, content hashes) and the fixtures flag.

    Part of every cache key. Re-ingest after the docs changed -> new hash -> old cached answers are never read again.
    """
    manifest = ROOT / "data" / "manifest.json"
    h = hashlib.sha256()
    h.update(manifest.read_bytes() if manifest.exists() else b"no-manifest")
    h.update(f"|fixtures={settings.index_fixtures}|chunking={cfg['chunking']['strategy']}".encode())
    return h.hexdigest()[:16]


def make_fingerprint(cfg: dict, settings: Settings) -> dict:
    """The parts of a cache key that come from configuration (the request adds the question and the doc_set)."""
    retrieval = {"retrieval": cfg["retrieval"], "rag": {k: cfg["rag"][k] for k in ("context_token_budget", "min_rerank_score", "temperature")}}
    return {
        "model": cfg["rag"]["model"],
        "prompt_version": cfg["rag"]["prompt_version"],
        "retrieval": hashlib.sha256(json.dumps(retrieval, sort_keys=True).encode()).hexdigest()[:16],
        "corpus": corpus_hash(cfg, settings),
    }


def make_toolbox(cfg: dict, retriever, status_fn: Callable) -> Toolbox:
    a = cfg["agent"]

    def make_tools(ctx: dict) -> dict[str, Callable]:
        def guarded_search(parsed):
            """search_docs plus the injection filter: a retrieved passage that reads like an instruction never reaches the model."""
            result = search_docs(parsed, retriever, k=a["search_k"])
            clean = []
            for item in result["results"]:
                verdict = injection.scan(f"{item['title']}\n{item['passage']}")
                if verdict.flagged:
                    ctx.setdefault("dropped", []).append({"url": item["url"], "rules": verdict.rules})
                    metrics.GUARD_BLOCKS.labels("injection_document", verdict.rules[0]).inc()
                else:
                    clean.append(item)
            return {"results": clean}

        return {"search_docs": guarded_search, "get_app_status": status_fn}

    return Toolbox(
        specs=tool_specs(load_descriptions(a["tools_version"]), ARG_MODELS),
        system=load_system(a["prompt_version"]),
        limits={k: a[k] for k in ("max_steps", "max_tokens", "max_usd", "max_seconds", "max_calls_per_step", "max_repeats")},
        prices=(a["price_input"], a["price_output"]),
        tool_timeout_s=a["tool_timeout_s"],
        max_searches=a["max_searches"],
        make_tools=make_tools,
    )


def _target(cfg_section: dict, key: str = "model"):
    from gateway.models import ModelTarget

    # A backup model keeps its own prices under "<key>_price_input" / "<key>_price_output".
    price_in = cfg_section.get(f"{key}_price_input", cfg_section.get("price_input"))
    price_out = cfg_section.get(f"{key}_price_output", cfg_section.get("price_output"))
    return ModelTarget(cfg_section[key], price_in, price_out)


async def build_resources(settings: Settings, cfg: dict) -> Resources:
    """The real thing: Redis, the HTTP client to the provider, the search index, the MCP app-status process."""
    from agent.fixtures import with_agent_fixtures
    from agent.mcp_host import AppStatusClient
    from gateway.failover import FailoverClient
    from gateway.models import ModelClient, make_async_client
    from rag.search import Retriever, load_chunks

    api_key = os.environ[cfg["openrouter"]["api_key_env"]]  # KeyError here is a clear startup failure, not a 500 later
    redis = Redis.from_url(settings.redis_url)
    await redis.ping()

    # ONE HTTP client for the process, created here. Not per request, not inside a route.
    http = make_async_client(cfg["openrouter"]["base_url"], api_key, cfg["openrouter"]["timeout_s"])
    fo = cfg["failover"]
    answer_model = FailoverClient(
        ModelClient(http, _target(cfg["rag"]), cfg["rag"]["temperature"], "primary"),
        ModelClient(http, _target(fo, "answer_backup_model"), cfg["rag"]["temperature"], "backup"),
        retries=fo["retries"], breaker_threshold=fo["breaker_threshold"], breaker_cooldown_s=fo["breaker_cooldown_s"],
    )
    agent_model = FailoverClient(
        ModelClient(http, _target(cfg["agent"]), cfg["agent"]["temperature"], "primary"),
        ModelClient(http, _target(fo, "agent_backup_model"), cfg["agent"]["temperature"], "backup"),
        retries=fo["retries"], breaker_threshold=fo["breaker_threshold"], breaker_cooldown_s=fo["breaker_cooldown_s"],
    )

    chunks = load_chunks(cfg["chunking"]["strategy"])
    if settings.index_fixtures:
        chunks = with_agent_fixtures(chunks)
    r = cfg["retrieval"]
    retriever = Retriever(chunks, cfg["embedding"]["model"], r["rerank_model"], r["candidates"], r["rrf_k"])

    status = AppStatusClient(settings.partner_id, tool_timeout_s=cfg["agent"]["tool_timeout_s"])
    try:
        status.start()
        status_fn = status.get_app_status
        closers = [status.close]
    except Exception:  # the app registry is optional: without it the tool reports an error and the agent says so
        def status_fn(_args):
            raise RuntimeError("the app-status server is not running")
        closers = []

    return assemble(settings, cfg, redis, retriever, answer_model, agent_model, status_fn, closers + [http.close, redis.aclose])


def assemble(settings, cfg, redis, retriever, answer_model, agent_model, status_fn, closers=None) -> Resources:
    """Wire the parts together. Shared by build_resources and the tests, so tests use the same wiring as production."""
    notes_dir = ROOT / "output" / "api-notes"
    return Resources(
        settings=settings, cfg=cfg, redis=redis, retriever=retriever,
        rag=RAG(cfg, retriever, None),
        answer_model=answer_model, agent_model=agent_model,
        toolbox=make_toolbox(cfg, retriever, status_fn),
        cache=ResponseCache(redis, settings.cache_ttl_s, settings.single_flight_wait_s),
        limiter=RateLimiter(redis, settings.rate_limit_per_minute, settings.rate_limit_window_s),
        budget=Budget(redis, settings.daily_budget_usd),
        jobs=JobStore(redis, settings.job_ttl_s),
        approvals=ApprovalStore(redis, notes_dir),
        sink=TraceSink(ROOT / settings.trace_log),
        fingerprint=make_fingerprint(cfg, settings),
        closers=list(closers or []),
    )

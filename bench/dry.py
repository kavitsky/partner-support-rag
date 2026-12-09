"""An in-process API on fakes, so the benchmark code path can be tested without a model, a network or money."""

from __future__ import annotations

import contextlib
import os
import tempfile
import tomllib
from pathlib import Path

import httpx
from fakeredis import FakeAsyncRedis

from api.main import create_app
from api.resources import assemble
from api.settings import Settings, hash_key
from agent.model import Reply, ToolCall
from tests.fakes import FakeModel, FakeRetriever

ROOT = Path(__file__).resolve().parent.parent
KEY = "bench-dry-key"


@contextlib.asynccontextmanager
async def _ctx():
    before = os.environ.get("TOKENIZER")
    os.environ["TOKENIZER"] = "approx"  # offline token counting; restored below so other tests keep the real one
    try:
        async with _inner() as pair:
            yield pair
    finally:
        if before is None:
            os.environ.pop("TOKENIZER", None)
        else:
            os.environ["TOKENIZER"] = before


@contextlib.asynccontextmanager
async def _inner():
    cfg = tomllib.loads((ROOT / "config.toml").read_text())
    a = cfg["api"]
    with tempfile.TemporaryDirectory() as tmp:
        settings = Settings(
            redis_url="redis://unused", api_keys={hash_key(KEY): "bench"}, rate_limit_per_minute=100000, rate_limit_window_s=60,
            daily_budget_usd=100.0, reserve_usd_answer=a["reserve_usd_answer"], reserve_usd_agent=a["reserve_usd_agent"],
            cache_ttl_s=60, single_flight_wait_s=2, job_ttl_s=60, job_concurrency=2, batch_max_questions=5, request_timeout_s=30,
            trace_log=str(Path(tmp) / "t.jsonl"), index_fixtures=False, partner_id="partner-north",
        )
        model = FakeModel(cfg["rag"]["model"])
        model.delay = 0.01
        # An agent that searches once and then answers: exercises the tool stage and the streamed tokens.
        search = Reply(None, [ToolCall("c1", "search_docs", '{"query": "rate limits"}')], 200, 30, False, model=model.model, usd=0.00003)
        final = Reply("The limit is 120 requests per minute [S1].", [], 300, 25, False, model=model.model, usd=0.00004)

        class Scripted(FakeModel):
            async def chat(self, messages, specs, on_token=None):
                self.turn = getattr(self, "turn", 0) + 1
                self.chat_replies = [search if len([m for m in messages if m["role"] == "tool"]) == 0 else final]
                self.calls = 0
                return await super().chat(messages, specs, on_token)

        agent = Scripted(cfg["agent"]["model"])
        agent.delay = 0.01
        redis = FakeAsyncRedis()
        res = assemble(settings, cfg, redis, FakeRetriever(), model, agent, lambda args: {"app_id": args.app_id})
        app = create_app(settings, res, cfg)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dry") as client:
                yield client, KEY
        await redis.aclose()


def dry_client():
    return _ctx()

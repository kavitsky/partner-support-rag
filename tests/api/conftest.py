"""Shared setup for the API tests: no network, no model, no Redis server, no downloaded corpus.

  * the model is a FakeModel (the real pipeline, guardrails and cache run on top of it);
  * Redis is fakeredis, which speaks the same commands (MULTI/EXEC, INCR, EXPIRE NX, SET NX) in memory;
  * the retriever is a FakeRetriever over three invented chunks, so a clean checkout needs no `make fetch`;
  * TOKENIZER=approx makes token counting offline (tiktoken would download its vocabulary file).
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fakeredis import FakeAsyncRedis

from agent.model import Reply
from api.main import create_app
from api.resources import assemble
from api.settings import Settings, hash_key
from tests.fakes import FakeModel, FakeRetriever, answer_json, tool_call_reply  # noqa: F401  (re-exported for the tests)

ROOT = Path(__file__).resolve().parent.parent.parent
KEY = "test-key-1"
OTHER_KEY = "test-key-2"
HEADERS = {"X-API-Key": KEY}


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENIZER", "approx")
    monkeypatch.delenv("FAULTS", raising=False)
    monkeypatch.chdir(tmp_path)  # anything that writes a relative path writes into a temp folder, not the repo


def load_cfg() -> dict:
    return tomllib.loads((ROOT / "config.toml").read_text())


@pytest.fixture
def cfg():
    return load_cfg()


@pytest.fixture
def settings(tmp_path, cfg):
    base = cfg["api"]
    return Settings(
        redis_url="redis://unused", api_keys={hash_key(KEY): "tester", hash_key(OTHER_KEY): "other"},
        rate_limit_per_minute=30, rate_limit_window_s=60, daily_budget_usd=base["daily_budget_usd"],
        reserve_usd_answer=base["reserve_usd_answer"], reserve_usd_agent=base["reserve_usd_agent"],
        cache_ttl_s=3600, single_flight_wait_s=5, job_ttl_s=3600, job_concurrency=3, batch_max_questions=5,
        request_timeout_s=30, trace_log=str(tmp_path / "traces.jsonl"), index_fixtures=False, partner_id="partner-north",
    )


@pytest.fixture
def model(cfg):
    # Named like the configured primary model: the cache only stores answers that came from the primary model.
    m = FakeModel(cfg["rag"]["model"])
    m.chat_replies = [Reply("Final answer.", [], 120, 20, False, model=m.model, usd=0.00002)]
    return m


@pytest.fixture
def retriever():
    return FakeRetriever()


@pytest_asyncio.fixture
async def redis():
    r = FakeAsyncRedis()
    yield r
    await r.aclose()


@pytest.fixture
def status_fn():
    def get_app_status(args):
        return {"app_id": args.app_id, "name": "North Portal", "status": "active"}

    return get_app_status


@pytest.fixture
def resources(settings, cfg, redis, retriever, model, status_fn):
    return assemble(settings, cfg, redis, retriever, model, model, status_fn)


@pytest_asyncio.fixture
async def aclient(resources):
    """An async HTTP client wired straight to the app (no socket). The lifespan runs, as in production."""
    app = create_app(resources.settings, resources, resources.cfg)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            client.app = app  # tests reach into it for dependency_overrides
            yield client

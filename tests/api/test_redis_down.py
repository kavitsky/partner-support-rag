"""Redis disappears while the API is running: every request gets a 503 in the normal error shape, and it is counted.

Before this, the rate-limit dependency (api/deps.py) raised a raw ConnectionError before the route's metrics ran: the
client got a plain-text 500 and /metrics showed nothing, so a Redis outage was invisible to the monitoring.

fakeredis can be "unplugged" (server.connected = False): every command then raises the real redis ConnectionError.
"""

from __future__ import annotations

import fakeredis
import httpx
import pytest_asyncio
from fakeredis import FakeAsyncRedis
from prometheus_client import REGISTRY
from redis.exceptions import ConnectionError as RedisConnectionError

from api.main import create_app
from api.resources import assemble
from tests.api.conftest import HEADERS


def sample(name: str, labels: dict) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest_asyncio.fixture
async def outage(settings, cfg, retriever, model, status_fn):
    """A running app whose Redis can be unplugged mid-life. Yields (client, server, resources)."""
    server = fakeredis.FakeServer()
    redis = FakeAsyncRedis(server=server)
    res = assemble(settings, cfg, redis, retriever, model, model, status_fn)
    app = create_app(res.settings, res, res.cfg)
    async with app.router.lifespan_context(app):  # startup needs Redis (the job sweep), so it is unplugged after this
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, server, res
            server.connected = True  # plugged back in so shutdown can clean up


def assert_redis_503(r: httpx.Response) -> None:
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "redis_unavailable"  # the normal error shape, not a plain-text 500
    assert int(r.headers["Retry-After"]) > 0


async def test_redis_down_before_the_route_is_a_counted_503(outage):
    client, server, _ = outage
    errors_before = sample("dependency_errors_total", {"dependency": "redis"})
    fivexx_before = sample("api_requests_total", {"endpoint": "answer", "status": "5xx"})
    server.connected = False
    r = await client.post("/v1/answer", json={"question": "What are the rate limits?"}, headers=HEADERS)
    assert_redis_503(r)
    # Visible on /metrics: the error counter and the 5xx share both move.
    assert sample("dependency_errors_total", {"dependency": "redis"}) == errors_before + 1
    assert sample("api_requests_total", {"endpoint": "answer", "status": "5xx"}) == fivexx_before + 1


async def test_redis_down_inside_the_route_is_a_503_with_the_trace_id(outage, monkeypatch):
    """The limit check passed, then Redis died (here: at the cache lookup). The client gets the trace id to report."""
    client, _, res = outage

    async def broken(*_args, **_kwargs):
        raise RedisConnectionError("connection lost")

    monkeypatch.setattr(res.cache, "get_or_compute", broken)
    r = await client.post("/v1/answer", json={"question": "What are the rate limits?"}, headers=HEADERS)
    assert_redis_503(r)
    assert r.json()["error"]["trace_id"]


async def test_redis_down_on_the_stream_is_a_503_not_an_open_stream(outage):
    client, server, _ = outage
    server.connected = False
    r = await client.post("/v1/agent/stream", json={"question": "What are the rate limits?"}, headers=HEADERS)
    assert_redis_503(r)


async def test_redis_down_on_jobs_is_a_503(outage):
    client, server, _ = outage
    server.connected = False
    assert_redis_503(await client.get("/v1/jobs/some-id", headers=HEADERS))
    assert (await client.get("/readyz")).status_code == 503   # readiness already said so; now the requests agree
    assert (await client.get("/healthz")).status_code == 200  # liveness stays up: restarting the API would not fix Redis

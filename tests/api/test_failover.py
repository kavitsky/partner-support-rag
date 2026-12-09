"""Step 5: a failing provider must not become a failing product. Retry once, switch model, then degrade honestly."""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio

from agent.model import ModelRejected, Reply
from api.main import create_app
from api.resources import assemble
from gateway.errors import ProviderUnavailable
from gateway.failover import RESET, FailoverClient
from gateway.models import injected_fault
from tests.api.conftest import HEADERS
from tests.fakes import FakeModel, answer_json


class Clock:
    """A clock the test moves by hand, so a 30 s breaker cooldown takes no real time."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class RoleModel(FakeModel):
    """A FakeModel that honors the FAULTS environment flag the same way the real ModelClient does."""

    def __init__(self, name, role):
        super().__init__(name)
        self.role = role
        self.fail_times = 0

    async def _enter(self):
        kind = injected_fault(self.role)
        if kind:
            self.calls += 1
            raise ProviderUnavailable(kind, f"FAULTS injected {kind}")
        if self.fail_times > 0:
            self.fail_times -= 1
            self.calls += 1
            raise ProviderUnavailable("server_error", "boom")
        await super()._enter()


async def no_sleep(_):
    return None


def make_client(retries=1, threshold=3, cooldown=30.0, clock=None):
    primary, backup = RoleModel("primary-model", "primary"), RoleModel("backup-model", "backup")
    client = FailoverClient(primary, backup, retries=retries, breaker_threshold=threshold, breaker_cooldown_s=cooldown, sleep=no_sleep, clock=clock or Clock())
    return client, primary, backup


async def call(client):
    return await client.complete_json([{"role": "user", "content": "q"}], {}, "x")


async def test_one_failure_is_retried_on_the_same_model():
    client, primary, backup = make_client()
    primary.fail_times = 1
    result = await call(client)
    assert result.model == "primary-model" and primary.calls == 2 and backup.calls == 0


async def test_persistent_failure_moves_to_the_backup():
    client, primary, backup = make_client()
    primary.fail_times = 99
    result = await call(client)
    assert result.model == "backup-model" and primary.calls == 2 and backup.calls == 1


async def test_both_down_raises_unavailable_not_a_random_error():
    client, primary, backup = make_client()
    primary.fail_times = backup.fail_times = 99
    with pytest.raises(ProviderUnavailable):
        await call(client)


async def test_rejected_requests_are_not_retried_or_failed_over():
    """A 401 or a bad request fails the same way everywhere. Switching model would hide a setup mistake."""
    client, primary, backup = make_client()

    async def reject(*a, **k):
        raise ModelRejected("HTTP 401")

    primary.complete_json = reject
    with pytest.raises(ModelRejected):
        await call(client)
    assert backup.calls == 0


async def test_breaker_opens_then_skips_the_dead_model_then_recovers():
    clock = Clock()
    client, primary, backup = make_client(retries=0, threshold=3, cooldown=30.0, clock=clock)
    primary.fail_times = 99
    for _ in range(3):
        await call(client)                      # three failures in a row: the breaker opens
    calls_when_open = primary.calls
    for _ in range(5):
        await call(client)
    assert primary.calls == calls_when_open     # open breaker: the dead model is not even tried
    clock.now += 31                             # cooldown over: one call is let through (half-open)
    primary.fail_times = 0
    result = await call(client)
    assert result.model == "primary-model"      # it answered, so the breaker closed
    assert (await call(client)).model == "primary-model"


async def test_midstream_failure_sends_reset_before_switching():
    client, primary, backup = make_client(retries=0)
    seen = []

    async def half_then_die(messages, specs, on_token=None):
        await on_token("partial ")
        raise ProviderUnavailable("timeout", "cut")

    primary.chat = half_then_die
    reply = await client.chat([{"role": "user", "content": "q"}], [], on_token=lambda t: seen.append(t))
    assert seen[0] == "partial " and RESET in seen and reply.model == "backup-model"


# ---------------------------------------------------------------- through the HTTP API, driven by the FAULTS flag

@pytest_asyncio.fixture
async def faulty_api(settings, cfg, redis, retriever, status_fn):
    primary, backup = RoleModel(cfg["rag"]["model"], "primary"), RoleModel("backup-model", "backup")
    primary.chat_replies = backup.chat_replies = [Reply("Final answer.", [], 100, 10, False, model="m", usd=0.00001)]
    client = FailoverClient(primary, backup, retries=1, breaker_threshold=50, sleep=no_sleep)
    res = assemble(settings, cfg, redis, retriever, client, client, status_fn)
    app = create_app(settings, res, cfg)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            c.primary, c.backup, c.res = primary, backup, res
            yield c


@pytest.mark.parametrize("flag", ["provider_503", "provider_timeout", "provider_429"])
async def test_api_still_answers_when_the_primary_is_down(faulty_api, monkeypatch, flag):
    monkeypatch.setenv("FAULTS", flag)
    r = await faulty_api.post("/v1/answer", json={"question": f"What is the rate limit? ({flag})"}, headers=HEADERS)
    assert r.status_code == 200 and r.json()["status"] == "answered"
    assert r.json()["usage"]["model"] == "backup-model"
    assert r.json()["cached"] is False
    again = await faulty_api.post("/v1/answer", json={"question": f"What is the rate limit? ({flag})"}, headers=HEADERS)
    assert again.json()["cached"] is False, "an answer from the backup model must not be cached as a normal answer"


async def test_api_503_with_retry_after_when_everything_is_down(faulty_api, monkeypatch):
    monkeypatch.setenv("FAULTS", "provider_503_all")
    r = await faulty_api.post("/v1/answer", json={"question": "A brand new question about limits"}, headers=HEADERS)
    assert r.status_code == 503 and r.json()["error"]["code"] == "provider_unavailable"
    assert int(r.headers["Retry-After"]) > 0
    assert (await faulty_api.post("/v1/agent", json={"question": "Another new question"}, headers=HEADERS)).status_code == 503


async def test_api_serves_a_degraded_cached_answer_when_everything_is_down(faulty_api, monkeypatch):
    q = {"question": "What is the rate limit for the Open API?"}
    assert (await faulty_api.post("/v1/answer", json=q, headers=HEADERS)).status_code == 200   # fills the stale copy
    for k in await faulty_api.res.redis.keys("cache:*"):
        await faulty_api.res.redis.delete(k)                                                    # the fresh copy expired
    monkeypatch.setenv("FAULTS", "provider_503_all")
    r = await faulty_api.post("/v1/answer", json=q, headers=HEADERS)
    assert r.status_code == 200 and r.json()["degraded"] is True


async def test_a_failed_provider_call_costs_nothing(faulty_api, monkeypatch):
    monkeypatch.setenv("FAULTS", "provider_503_all")
    await faulty_api.post("/v1/answer", json={"question": "A brand new question about limits"}, headers=HEADERS)
    assert await faulty_api.res.budget.spent_micro("tester") == 0

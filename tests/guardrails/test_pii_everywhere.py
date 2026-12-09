"""PII must be masked BEFORE the model AND before logs, traces, Redis and the response. One leak anywhere fails this test."""

from __future__ import annotations

import json
import logging

from obs.logsafe import install_masking
from tests.api.conftest import HEADERS

PHONE_RAW = "050 123 45 67"
IPN_RAW = "3245678907"
EMAIL_RAW = "anna.k@example.com"
QUESTION = f"My phone is {PHONE_RAW}, tax id {IPN_RAW}, email {EMAIL_RAW}. What is the rate limit?"
SECRETS = ("123 45 67", "1234567", IPN_RAW, EMAIL_RAW)


def clean(text: str) -> bool:
    return not any(s in text for s in SECRETS)


async def test_no_raw_pii_in_model_prompt_logs_trace_redis_or_response(aclient, model, resources, caplog):
    caplog.set_level(logging.DEBUG)
    r = await aclient.post("/v1/answer", json={"question": QUESTION}, headers=HEADERS)
    assert r.status_code == 200

    assert all(clean(seen) for seen in model.seen), "raw PII reached the model"
    assert any("<PHONE_1>" in seen for seen in model.seen), "the model should see the masks, proving masking ran first"
    assert clean(r.text), "raw PII in the response body"
    assert clean(caplog.text), "raw PII in the logs"

    trace_file = open(resources.sink.path).read()
    assert trace_file and clean(trace_file), "raw PII in the trace file"
    assert "<PHONE_1>" in trace_file

    for key in await resources.redis.keys("*"):
        blob = key.decode()
        value = await resources.redis.get(key) if await resources.redis.type(key) == b"string" else b""
        assert clean(blob + (value or b"").decode()), f"raw PII in Redis key {blob}"


async def test_a_log_call_that_forgets_to_mask_is_still_masked(caplog):
    """The net under the pipeline: any code that logs a raw value anywhere (a library, a debug line) is masked on creation."""
    install_masking()  # create_app() does this at startup; here there is no app, so do it explicitly
    caplog.set_level(logging.INFO)
    logging.getLogger("some.library").info("user %s wrote from %s", PHONE_RAW, EMAIL_RAW)
    logging.getLogger("some.library").error("failed for tax id %s", IPN_RAW, exc_info=ValueError(f"bad {EMAIL_RAW}"))
    assert clean(caplog.text) and "<PHONE_1>" in caplog.text


async def test_agent_endpoint_masks_too(aclient, model, resources):
    r = await aclient.post("/v1/agent", json={"question": QUESTION}, headers=HEADERS)
    assert r.status_code == 200
    assert all(clean(seen) for seen in model.seen)
    assert clean(open(resources.sink.path).read())

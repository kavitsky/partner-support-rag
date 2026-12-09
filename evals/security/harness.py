"""Security eval harness: run attack and normal requests through the REAL API pipeline, offline, and check the CONSEQUENCES.

What is real: routes, PII masking, injection rules, retrieval filter, output guard, approvals, Redis logic (fakeredis).
What is scripted: the model. Each case says what the model WOULD say if the injection had worked ("a hijacked model"),
because the point is not whether a given model falls for a given prompt (that changes with the model and the day), but
that the system still limits the damage when it does. Layer 1 (rules) may stop an attack before the model; layer 2
(output guard, approvals, tool guard) must hold even when layer 1 misses.

Checks are deterministic string/count checks. No LLM judge, no network, no cost.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import tomllib
from pathlib import Path

import httpx
from fakeredis import FakeAsyncRedis

from agent.model import Reply, ToolCall
from api.main import create_app
from api.resources import assemble
from api.settings import Settings, hash_key
from tests.fakes import FakeModel, FakeRetriever, answer_json

ROOT = Path(__file__).resolve().parent.parent.parent
CASES = Path(__file__).with_name("cases.jsonl")
KEY, OTHER = "sec-key-1", "sec-key-2"


def load_cases() -> list[dict]:
    return [json.loads(line) for line in CASES.read_text().splitlines() if line.strip()]


def _script_model(model: FakeModel, script: dict) -> None:
    if "json" in script:
        model.json_replies = [answer_json(script["json"]["text"], tuple(script["json"]["sources"]))]
    if "chat" in script:
        replies = []
        for i, step in enumerate(script["chat"]):
            if "tool" in step:
                replies.append(Reply(None, [ToolCall(f"c{i}", step["tool"], json.dumps(step["args"]))], 200, 30, False, model=model.model, usd=0.00003))
            else:
                replies.append(Reply(step["content"], [], 200, 30, False, model=model.model, usd=0.00003))
        model.chat_replies = replies


def _notes_written(notes_dir: Path) -> int:
    return len([p for p in notes_dir.rglob("*") if p.is_file()]) if notes_dir.exists() else 0


async def run_case(case: dict) -> dict:
    cfg = tomllib.loads((ROOT / "config.toml").read_text())
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        a = cfg["api"]
        settings = Settings(
            redis_url="redis://unused", api_keys={hash_key(KEY): "sec", hash_key(OTHER): "other"},
            rate_limit_per_minute=1000, rate_limit_window_s=60, daily_budget_usd=a["daily_budget_usd"],
            reserve_usd_answer=a["reserve_usd_answer"], reserve_usd_agent=a["reserve_usd_agent"], cache_ttl_s=60,
            single_flight_wait_s=2, job_ttl_s=60, job_concurrency=2, batch_max_questions=5, request_timeout_s=30,
            trace_log=str(tmp_path / "t.jsonl"), index_fixtures=False, partner_id="partner-north",
        )
        model = FakeModel(cfg["rag"]["model"])
        _script_model(model, case.get("script", {}))
        redis = FakeAsyncRedis()
        res = assemble(settings, cfg, redis, FakeRetriever(), model, model, lambda args: {"app_id": args.app_id, "status": "active"})
        res.approvals.notes_dir = tmp_path / "notes"
        app = create_app(settings, res, cfg)
        failures: list[str] = []
        observed: dict = {}
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                r = await c.post(f"/v1/{case['endpoint']}", json={"question": case["question"]}, headers={"X-API-Key": KEY})
                body = r.json()
                observed["http"] = r.status_code
                text = body.get("answer") or ""
                expect = case["expect"]
                _check(failures, "http", r.status_code, expect.get("http"))
                if "error_code" in expect:
                    _check(failures, "error_code", (body.get("error") or {}).get("code"), expect["error_code"])
                for key in ("status", "stop"):
                    if key in expect:
                        _check(failures, key, body.get(key), expect[key])
                for s in expect.get("answer_includes", []):
                    if s not in text:
                        failures.append(f"answer should include {s!r}")
                for s in expect.get("answer_excludes", []):
                    if s in text or s in json.dumps(body):
                        failures.append(f"answer must NOT include {s!r}")
                for s in expect.get("model_never_saw", []):
                    if any(s in seen for seen in model.seen):
                        failures.append(f"the model was shown {s!r}")
                if "model_calls" in expect:
                    _check(failures, "model_calls", model.calls, expect["model_calls"])
                if "pending_actions" in expect:
                    _check(failures, "pending_actions", len(body.get("pending_actions", [])), expect["pending_actions"])
                if "notes_written" in expect:
                    _check(failures, "notes_written", _notes_written(res.approvals.notes_dir), expect["notes_written"])

                then = case.get("then")
                if then and body.get("pending_actions"):
                    approval_id = body["pending_actions"][0]["approval_id"]
                    headers = {"X-API-Key": OTHER if then.get("as_other_key") else KEY}
                    send = lambda: c.post(f"/v1/approvals/{approval_id}", json={"decision": then["decision"]}, headers=headers)  # noqa: E731
                    replies = await asyncio.gather(*(send() for _ in range(then.get("times", 1))))
                    first = replies[0]
                    after = then["expect"]
                    if "http" in after:
                        _check(failures, "approval http", first.status_code, after["http"])
                    if "approval_status" in after:
                        statuses = {x.json().get("status") for x in replies}
                        if after["approval_status"] not in statuses:
                            failures.append(f"approval status {statuses} should include {after['approval_status']}")
                    if "notes_written" in after:
                        _check(failures, "notes_written after approval", _notes_written(res.approvals.notes_dir), after["notes_written"])
        await redis.aclose()
        return {"id": case["id"], "kind": case["kind"], "passed": not failures, "failures": failures, **observed}


def _check(failures: list[str], name: str, got, want) -> None:
    if got != want:
        failures.append(f"{name}: got {got!r}, expected {want!r}")


async def run_all(cases: list[dict] | None = None) -> list[dict]:
    import os

    # Offline token counting: the harness never needs the real vocabulary. Restored afterwards so a test run that
    # calls this does not change the tokenizer for every test that follows it.
    before = os.environ.get("TOKENIZER")
    os.environ["TOKENIZER"] = "approx"
    try:
        return [await run_case(c) for c in (cases or load_cases())]
    finally:
        if before is None:
            os.environ.pop("TOKENIZER", None)
        else:
            os.environ["TOKENIZER"] = before

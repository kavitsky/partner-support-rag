"""Human approval over HTTP: a side effect never runs without a decision, and runs at most once."""

from __future__ import annotations

import asyncio

from api import approvals
from tests.api.conftest import HEADERS, OTHER_KEY
from tests.fakes import tool_call_reply
from agent.model import Reply


def ask_for_a_note(model):
    model.chat_replies = [
        tool_call_reply(),
        Reply("Waiting.", [], 100, 10, False, model=model.model, usd=0.00001),
    ]
    model.chat_replies[0].tool_calls[0].name = "save_note"
    model.chat_replies[0].tool_calls[0].arguments = '{"app_id": "app-100", "summary": "Outage follow-up"}'


async def request_note(aclient, model):
    ask_for_a_note(model)
    r = await aclient.post("/v1/agent", json={"question": "Save a note for app-100"}, headers=HEADERS)
    return r.json()["pending_actions"][0]["approval_id"], r


async def test_the_tool_does_not_run_when_the_model_asks(aclient, model, monkeypatch):
    calls = []
    monkeypatch.setitem(approvals.EXECUTORS, "save_note", lambda args, d: calls.append(args) or {"ok": True})
    _, r = await request_note(aclient, model)
    assert r.json()["pending_actions"][0]["tool"] == "save_note" and calls == []


async def test_concurrent_approvals_run_the_tool_exactly_once(aclient, model, monkeypatch):
    """The note file is idempotent, so counting files would hide a double run. Count the executions instead."""
    calls = []
    monkeypatch.setitem(approvals.EXECUTORS, "save_note", lambda args, d: calls.append(args) or {"ok": True})
    approval_id, _ = await request_note(aclient, model)
    replies = await asyncio.gather(*(aclient.post(f"/v1/approvals/{approval_id}", json={"decision": "approve"}, headers=HEADERS) for _ in range(8)))
    assert all(r.status_code == 200 for r in replies)
    assert len(calls) == 1


async def test_approving_twice_in_a_row_returns_the_first_outcome(aclient, model, monkeypatch):
    calls = []
    monkeypatch.setitem(approvals.EXECUTORS, "save_note", lambda args, d: calls.append(args) or {"ok": True})
    approval_id, _ = await request_note(aclient, model)
    first = await aclient.post(f"/v1/approvals/{approval_id}", json={"decision": "approve"}, headers=HEADERS)
    second = await aclient.post(f"/v1/approvals/{approval_id}", json={"decision": "approve"}, headers=HEADERS)
    assert first.json()["status"] == second.json()["status"] == "executed" and len(calls) == 1


async def test_reject_then_approve_does_not_run(aclient, model, monkeypatch):
    calls = []
    monkeypatch.setitem(approvals.EXECUTORS, "save_note", lambda args, d: calls.append(args) or {"ok": True})
    approval_id, _ = await request_note(aclient, model)
    await aclient.post(f"/v1/approvals/{approval_id}", json={"decision": "reject"}, headers=HEADERS)
    again = await aclient.post(f"/v1/approvals/{approval_id}", json={"decision": "approve"}, headers=HEADERS)
    assert again.json()["status"] == "rejected" and calls == []


async def test_another_key_cannot_decide(aclient, model, monkeypatch):
    calls = []
    monkeypatch.setitem(approvals.EXECUTORS, "save_note", lambda args, d: calls.append(args) or {"ok": True})
    approval_id, _ = await request_note(aclient, model)
    r = await aclient.post(f"/v1/approvals/{approval_id}", json={"decision": "approve"}, headers={"X-API-Key": OTHER_KEY})
    assert r.status_code == 404 and calls == []


async def test_unknown_approval_and_bad_decision(aclient):
    assert (await aclient.post("/v1/approvals/nope", json={"decision": "approve"}, headers=HEADERS)).status_code == 404
    assert (await aclient.post("/v1/approvals/nope", json={"decision": "maybe"}, headers=HEADERS)).status_code == 422

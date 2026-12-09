"""Human approval for side effects, over HTTP.

The CLI asks "Allow? [y/N]" on the keyboard. An API has no keyboard, so the same rule becomes two requests:

  1. POST /v1/agent   the model asks for save_note. The guard does NOT run it. It stores the request in Redis as
                      `pending`, and the response lists it under `pending_actions` with an approval_id.
  2. POST /v1/approvals/{id}  {"decision": "approve"}   a person (or the client's UI) decides. Only now does CODE run
                      save_note, with the arguments that were validated and stored in step 1.

Nothing a document or a question says can skip step 2: "the operator already approved" is just text to the model, and
the only thing that runs the tool is this function. The model never sees the approval id, never chooses the arguments
of the stored action after the fact, and cannot call the endpoint (it has no HTTP tool).

An approval belongs to the API key that created it; another key gets the same 404 as for an unknown id.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path

from redis.asyncio import Redis

from agent.notes import save_note
from agent.schemas import NoteArgs

APPROVAL_TTL_S = 3600
# The tools whose result is a change in the world. Same set as agent/guard.py SIDE_EFFECTS.
EXECUTORS = {"save_note": lambda args, notes_dir: save_note(NoteArgs.model_validate(args), notes_dir)}


class ApprovalStore:
    def __init__(self, redis: Redis, notes_dir: Path, ttl_s: int = APPROVAL_TTL_S):
        self.redis, self.notes_dir, self.ttl_s = redis, notes_dir, ttl_s

    @staticmethod
    def _key(approval_id: str) -> str:
        return f"approval:{approval_id}"

    async def create(self, approval_id: str, owner: str, tool: str, args: dict) -> None:
        await self.redis.hset(self._key(approval_id), mapping={
            "owner": owner, "tool": tool, "args": json.dumps(args, ensure_ascii=False),
            "status": "pending", "result": "", "created_at": time.time(),
        })
        await self.redis.expire(self._key(approval_id), self.ttl_s)

    async def decide(self, approval_id: str, owner: str, decision: str) -> dict | None:
        """Apply a decision. None = unknown id or someone else's. A decided approval returns its stored outcome."""
        raw = await self.redis.hgetall(self._key(approval_id))
        if not raw:
            return None
        item = {k.decode(): v.decode() for k, v in raw.items()}
        if item["owner"] != owner:
            return None
        if item["status"] != "pending":  # a second click must not run the tool again
            return {"approval_id": approval_id, "status": item["status"], "tool": item["tool"], "result": json.loads(item["result"] or "null")}
        if decision == "reject":
            await self.redis.hset(self._key(approval_id), mapping={"status": "rejected"})
            return {"approval_id": approval_id, "status": "rejected", "tool": item["tool"], "result": None}
        # Two clicks at the same moment would both read "pending" above. Only the request that wins this SET NX may run
        # the tool; the other one reports the current state. Without it a double click writes the note twice.
        if not await self.redis.set(f"approval-claim:{approval_id}", "1", nx=True, ex=self.ttl_s):
            return {"approval_id": approval_id, "status": "in_progress", "tool": item["tool"], "result": None}
        executor = EXECUTORS.get(item["tool"])
        if executor is None:  # a tool name that is not a known side effect is never run
            await self.redis.hset(self._key(approval_id), mapping={"status": "rejected"})
            return {"approval_id": approval_id, "status": "rejected", "tool": item["tool"], "result": None}
        result = await asyncio.to_thread(executor, json.loads(item["args"]), self.notes_dir)
        await self.redis.hset(self._key(approval_id), mapping={"status": "executed", "result": json.dumps(result, ensure_ascii=False)})
        return {"approval_id": approval_id, "status": "executed", "tool": item["tool"], "result": result}


def new_approval_id() -> str:
    return uuid.uuid4().hex

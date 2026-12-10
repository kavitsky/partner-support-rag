"""Background jobs: 202 + job_id, status in Redis, and an honest answer to "what if the server restarts?".

WHY NOT A QUEUE WITH A WORKER (Celery, arq, RQ)
  A worker gives durability: a job survives a restart and is retried. It also adds a second service, a retry policy,
  a dead-letter question and about two more hours. The jobs here are batches of docs questions: cheap to repeat, and
  the client already holds the list. So the choice is an asyncio task in the API process, with the STATUS in Redis:

  - the client can poll GET /v1/jobs/{id} from any replica, and the status outlives the process;
  - the WORK does not. If the process dies, a job that was `running` is lost. On the next start, `sweep_interrupted`
    marks every such job `interrupted` (with the reason) instead of leaving it `running` forever, and the client
    resubmits. An Idempotency-Key header makes the resubmit safe: the same key returns the same job id while it exists.
  - single replica assumed: the sweep marks ALL running jobs. With several replicas, give each job an instance id and a
    heartbeat and sweep only stale ones. That, or arq, is the upgrade path.

  A graceful shutdown (SIGTERM) cancels the tasks and marks them `interrupted` the same way.

Statuses: queued -> running -> done | failed | interrupted
"""

from __future__ import annotations

import json
import time
import uuid

from redis.asyncio import Redis

STATUSES = ("queued", "running", "done", "failed", "interrupted")


class JobStore:
    def __init__(self, redis: Redis, ttl_s: int):
        self.redis, self.ttl_s = redis, ttl_s

    @staticmethod
    def _key(job_id: str) -> str:
        return f"job:{job_id}"

    @staticmethod
    def _results_key(job_id: str) -> str:
        # A Redis LIST, one item per finished question. RPUSH appends in one atomic command, so questions that finish at
        # the same moment cannot overwrite each other (a read-modify-write of one JSON field could lose a row).
        return f"job:{job_id}:results"

    async def create(self, owner: str, kind: str, total: int, idempotency_key: str | None = None) -> tuple[str, bool]:
        """Create a job. Returns (job_id, created). With the same idempotency key the existing job id comes back."""
        job_id = uuid.uuid4().hex
        if idempotency_key:
            idem = f"idem:{owner}:{idempotency_key}"
            if not await self.redis.set(idem, job_id, nx=True, ex=self.ttl_s):
                existing = (await self.redis.get(idem)).decode()
                return existing, False
        now = time.time()
        await self.redis.hset(self._key(job_id), mapping={
            "owner": owner, "kind": kind, "status": "queued", "total": total,
            "error": "", "created_at": now, "updated_at": now,
        })
        await self.redis.expire(self._key(job_id), self.ttl_s)
        return job_id, True

    async def get(self, job_id: str, owner: str) -> dict | None:
        """The job, or None when it does not exist OR belongs to someone else (the same answer, so ids cannot be probed)."""
        raw = await self.redis.hgetall(self._key(job_id))
        if not raw:
            return None
        job = {k.decode(): v.decode() for k, v in raw.items()}
        if job["owner"] != owner:
            return None
        results = [json.loads(item) for item in await self.redis.lrange(self._results_key(job_id), 0, -1)]
        return {
            "job_id": job_id, "kind": job["kind"], "status": job["status"],
            "total": int(job["total"]), "completed": len(results),  # counted from the list, so it always matches it
            "results": results, "error": job["error"] or None,
            "created_at": float(job["created_at"]), "updated_at": float(job["updated_at"]),
        }

    async def set_status(self, job_id: str, status: str, error: str = "") -> None:
        assert status in STATUSES
        await self.redis.hset(self._key(job_id), mapping={"status": status, "error": error, "updated_at": time.time()})
        if status == "running":
            await self.redis.sadd("jobs:running", job_id)
        else:
            await self.redis.srem("jobs:running", job_id)

    async def add_result(self, job_id: str, result: dict) -> None:
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.rpush(self._results_key(job_id), json.dumps(result, ensure_ascii=False))
            pipe.expire(self._results_key(job_id), self.ttl_s)  # the list expires with its job
            pipe.hset(self._key(job_id), "updated_at", time.time())
            await pipe.execute()

    async def sweep_interrupted(self, reason: str = "the server restarted while the job was running") -> int:
        """Mark every job still `running` as interrupted. Called at startup and on graceful shutdown."""
        ids = [i.decode() for i in await self.redis.smembers("jobs:running")]
        for job_id in ids:
            await self.set_status(job_id, "interrupted", reason)
        return len(ids)

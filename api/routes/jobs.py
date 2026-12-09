"""POST /v1/jobs/batch -> 202 + job_id, GET /v1/jobs/{id} -> status. See api/jobs.py for the restart behavior."""

from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter, Depends, Header, Response

from api import metrics_helpers
from api.deps import Principal, get_resources, rate_limited
from api.errors import ApiError
from api.pipeline import prepare_agent, run_agent_request, run_answer
from api.resources import Resources
from api.schemas import AgentRequest, AnswerRequest, BatchRequest, JobAccepted, JobStatus
from obs import metrics
from obs.trace import Trace

router = APIRouter(prefix="/v1", tags=["jobs"])
log = logging.getLogger("api")


async def _one(res: Resources, principal: Principal, req: BatchRequest, index: int, question: str) -> dict:
    """One question of a batch. A failure becomes a result row, not a failed job: 19 good answers are worth keeping."""
    trace = Trace(f"job.{req.kind}", principal.key_id)
    try:
        if req.kind == "answer":
            out = await run_answer(res, res.answer_model, principal, AnswerRequest(question=question, doc_set=req.doc_set), trace)
            return {"index": index, "ok": True, "status": out["status"], "answer": out["answer"], "cached": out["cached"], "usage": out["usage"], "trace_id": out["trace_id"]}
        prepared = await prepare_agent(res, principal, AgentRequest(question=question), trace)
        out = await run_agent_request(res, res.agent_model, principal, prepared, trace)
        return {"index": index, "ok": True, "status": out["stop"], "answer": out["answer"], "pending_actions": out["pending_actions"], "usage": out["usage"], "trace_id": out["trace_id"]}
    except ApiError as e:
        trace.attrs["error"] = e.code
        return {"index": index, "ok": False, "error": e.code, "message": e.message, "trace_id": trace.trace_id}
    except Exception as e:
        trace.attrs["error"] = type(e).__name__
        log.error("unhandled %s in job item (trace %s)", type(e).__name__, trace.trace_id)
        return {"index": index, "ok": False, "error": "internal_error", "message": "Something went wrong on our side.", "trace_id": trace.trace_id}
    finally:
        metrics_helpers.record_usage(trace)
        await asyncio.to_thread(res.sink.write, trace)


async def run_job(res: Resources, principal: Principal, job_id: str, req: BatchRequest) -> None:
    metrics.JOBS_RUNNING.inc()
    try:
        await res.jobs.set_status(job_id, "running")
        gate = asyncio.Semaphore(res.settings.job_concurrency)  # a batch must not take the whole server

        async def guarded(i: int, q: str) -> None:
            async with gate:
                await res.jobs.add_result(job_id, await _one(res, principal, req, i, q))

        await asyncio.gather(*(guarded(i, q) for i, q in enumerate(req.questions)))
        await res.jobs.set_status(job_id, "done")
        metrics.JOBS.labels("done").inc()
    except asyncio.CancelledError:
        await res.jobs.set_status(job_id, "interrupted", "the server was shutting down")
        metrics.JOBS.labels("interrupted").inc()
        raise
    except Exception as e:
        await res.jobs.set_status(job_id, "failed", type(e).__name__)
        metrics.JOBS.labels("failed").inc()
    finally:
        metrics.JOBS_RUNNING.dec()


@router.post("/jobs/batch", status_code=202, response_model=JobAccepted)
async def submit(
    req: BatchRequest, response: Response,
    principal: Principal = Depends(rate_limited), res: Resources = Depends(get_resources),
    idempotency_key: str | None = Header(default=None, max_length=100),
) -> dict:
    if len(req.questions) > res.settings.batch_max_questions:
        raise ApiError(422, "batch_too_large", f"At most {res.settings.batch_max_questions} questions per batch.")
    job_id, created = await res.jobs.create(principal.key_id, req.kind, len(req.questions), idempotency_key)
    if created:
        task = asyncio.create_task(run_job(res, principal, job_id, req))
        res.tasks.add(task)
        task.add_done_callback(res.tasks.discard)
    status = "queued" if created else (await res.jobs.get(job_id, principal.key_id) or {"status": "queued"})["status"]
    response.headers["Location"] = f"/v1/jobs/{job_id}"
    return {"job_id": job_id, "status": status, "status_url": f"/v1/jobs/{job_id}"}


@router.get("/jobs/{job_id}", response_model=JobStatus)
async def status(job_id: str, principal: Principal = Depends(rate_limited), res: Resources = Depends(get_resources)) -> dict:
    job = await res.jobs.get(job_id, principal.key_id)
    if job is None:
        raise ApiError(404, "job_not_found", "No job with this id for your API key.")
    return job

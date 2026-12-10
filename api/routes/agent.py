"""POST /v1/agent (JSON) and POST /v1/agent/stream (Server-Sent Events): the block 3 agent over HTTP.

SSE in one paragraph: the response stays open and the server writes text blocks `event: <name>\ndata: <json>\n\n`
as things happen. The browser (EventSource) or any HTTP client reads them one by one. It is one-way (server to client),
works over plain HTTP, and is what chat UIs use to show text as it is produced.

Events of the stream:
  start   {"trace_id"}                      the request was accepted
  stage   {"type": "model"|"tool", ...}     a model call or a tool call finished (name, status, ms)
  token   {"text"}                          a piece of the answer text
  reset   {}                                the model was switched mid-answer: discard the text shown so far
  final   the same body as POST /v1/agent   always the last event on success
  error   {"code", "message", "trace_id"}   the run failed (provider down, timeout)
Checks that must fail BEFORE the stream opens (bad input 422, bad key 401, rate limit 429, daily budget 429, blocked 400)
keep their real HTTP status: a stream that opens with 200 and then says "error" would hide them from every client.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError

from api import metrics_helpers
from api.deps import Principal, get_agent_model, get_resources, rate_limited
from api.errors import ApiError, redis_unavailable
from api.pipeline import prepare_agent, run_agent_request
from api.resources import Resources
from api.routes.answer import ERRORS
from api.schemas import AgentRequest, AgentResponse
from gateway.failover import RESET
from obs import metrics
from obs.trace import Trace

router = APIRouter(prefix="/v1", tags=["agent"])
log = logging.getLogger("api")


@router.post("/agent", response_model=AgentResponse, responses=ERRORS)
async def agent(
    req: AgentRequest,
    principal: Principal = Depends(rate_limited),
    res: Resources = Depends(get_resources),
    model=Depends(get_agent_model),
) -> dict:
    trace = Trace("agent", principal.key_id)
    started = time.perf_counter()
    async with metrics_helpers.observe("agent", trace, res, started):
        prepared = await prepare_agent(res, principal, req, trace)
        return await run_agent_request(res, model, principal, prepared, trace)


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/agent/stream", responses={**ERRORS, 200: {"content": {"text/event-stream": {}}, "description": "Server-Sent Events"}})
async def agent_stream(
    req: AgentRequest,
    principal: Principal = Depends(rate_limited),
    res: Resources = Depends(get_resources),
    model=Depends(get_agent_model),
) -> StreamingResponse:
    trace = Trace("agent.stream", principal.key_id)
    started = time.perf_counter()
    # Refusals first, with their real status codes. If this raises, no stream is opened.
    try:
        prepared = await prepare_agent(res, principal, req, trace)
    except ApiError as e:
        trace.attrs["error"] = e.code
        metrics.REQUESTS.labels("agent.stream", metrics.status_class(e.status)).inc()
        await asyncio.to_thread(res.sink.write, trace)
        raise

    queue: asyncio.Queue = asyncio.Queue()

    async def on_event(ev: dict) -> None:
        await queue.put(("stage", ev))

    async def on_token(text: str) -> None:
        await queue.put(("reset", {}) if text == RESET else ("token", {"text": text}))

    async def work() -> None:
        status = 200
        metrics.IN_FLIGHT.inc()
        try:
            body = await run_agent_request(res, model, principal, prepared, trace, on_event, on_token)
            await queue.put(("final", body))
        except ApiError as e:
            status = e.status
            trace.attrs["error"] = e.code
            await queue.put(("error", {"code": e.code, "message": e.message, "trace_id": trace.trace_id}))
        except asyncio.CancelledError:
            status = 499  # the client went away; the budget was settled in run_agent_request
            trace.attrs["error"] = "client_disconnected"
            raise
        except RedisError:
            # The stream is already open (200), so the status cannot change: say it in the error event instead.
            status = 503
            trace.attrs["error"] = "redis_unavailable"
            metrics.DEPENDENCY_ERRORS.labels("redis").inc()
            e = redis_unavailable(trace.trace_id)
            await queue.put(("error", {"code": e.code, "message": e.message, "trace_id": trace.trace_id}))
        except Exception as e:  # type name only: the message could hold user text
            status = 500
            trace.attrs["error"] = type(e).__name__
            log.error("unhandled %s in agent.stream (trace %s)", type(e).__name__, trace.trace_id)
            await queue.put(("error", {"code": "internal_error", "message": "Something went wrong on our side.", "trace_id": trace.trace_id}))
        finally:
            metrics.IN_FLIGHT.dec()
            metrics.REQUESTS.labels("agent.stream", metrics.status_class(status)).inc()
            metrics.LATENCY.labels("agent.stream").observe(time.perf_counter() - started)
            metrics_helpers.record_usage(trace)
            trace.attrs["status"] = status
            await asyncio.to_thread(res.sink.write, trace)
            await queue.put(None)

    task = asyncio.create_task(work())
    res.tasks.add(task)
    task.add_done_callback(res.tasks.discard)

    async def events():
        try:
            yield sse("start", {"trace_id": trace.trace_id})
            while (item := await queue.get()) is not None:
                yield sse(*item)
        finally:
            task.cancel()  # a client that disconnects mid-stream stops the model calls it no longer wants

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},  # no-buffering header for nginx-style proxies
    )

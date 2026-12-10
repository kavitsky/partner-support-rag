"""One place that wraps a request with metrics, the trace file and a safe error shape.

`async with observe(...)`: counts the request by status class, times it, writes the trace line (masked), and turns an
unexpected exception into a logged type name (never the message, which could hold user text) and a plain 500 body.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager

from redis.exceptions import RedisError

from api.errors import ApiError, redis_unavailable
from obs import metrics

log = logging.getLogger("api")


def record_usage(trace) -> None:
    """Tokens and money per model, taken from the same spans the trace file shows (one source, two outputs)."""
    for span in trace.spans:
        if span["name"] == "model" and span.get("model"):
            metrics.TOKENS.labels(span["model"], "in").inc(span.get("tokens_in") or 0)
            metrics.TOKENS.labels(span["model"], "out").inc(span.get("tokens_out") or 0)
            metrics.COST.labels(span["model"]).inc(span.get("usd") or 0.0)


@asynccontextmanager
async def observe(endpoint: str, trace, res, started: float):
    status = 200
    metrics.IN_FLIGHT.inc()
    try:
        yield
    except ApiError as e:
        status = e.status
        trace.attrs["error"] = e.code
        raise
    except RedisError as e:
        # Redis died after the request got past the limit check (budget, cache, approvals): a 503 to retry, not a bug.
        status = 503
        trace.attrs["error"] = "redis_unavailable"
        metrics.DEPENDENCY_ERRORS.labels("redis").inc()
        log.error("redis unavailable (%s) in %s (trace %s)", type(e).__name__, endpoint, trace.trace_id)
        raise redis_unavailable(trace.trace_id) from e
    except Exception as e:
        status = 500
        trace.attrs["error"] = type(e).__name__
        log.error("unhandled %s in %s (trace %s)", type(e).__name__, endpoint, trace.trace_id)  # type only: no user text
        raise ApiError(500, "internal_error", "Something went wrong on our side.", trace_id=trace.trace_id) from e
    finally:
        metrics.IN_FLIGHT.dec()
        elapsed = time.perf_counter() - started
        metrics.REQUESTS.labels(endpoint, metrics.status_class(status)).inc()
        metrics.LATENCY.labels(endpoint).observe(elapsed)
        for stage, ms in trace.stage_ms().items():
            metrics.STAGE.labels(stage.split(":")[0]).observe(ms / 1000)
        record_usage(trace)
        trace.attrs["status"] = status
        await asyncio.to_thread(res.sink.write, trace)  # file append: off the event loop

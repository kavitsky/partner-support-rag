"""One error shape for everything the API refuses: {"error": {"code", "message", "trace_id"}}, plus the right headers."""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

# Redis is down: a restart of the container usually brings it back within seconds, so ask the client to retry soon.
REDIS_RETRY_AFTER_S = 5


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict[str, str] | None = None, trace_id: str | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.headers, self.trace_id = status, code, message, headers or {}, trace_id


def redis_unavailable(trace_id: str | None = None) -> ApiError:
    """The one answer for "Redis is unreachable", wherever it is noticed (auth/limit, budget, cache, jobs, approvals).

    503, not 500: the request was fine and our dependency is down, so the client should retry, and Retry-After says when.
    The request is refused rather than served without Redis: without it there is no rate limit and no budget, and an
    API that keeps spending money with its limits switched off is worse than one that is briefly down.
    """
    return ApiError(
        503, "redis_unavailable", "A service the API depends on is unavailable right now. Try again shortly.",
        {"Retry-After": str(REDIS_RETRY_AFTER_S)}, trace_id,
    )


def error_response(status: int, code: str, message: str, headers: dict[str, str] | None = None, trace_id: str | None = None) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message, "trace_id": trace_id}}, status_code=status, headers=headers or {},
    )


async def api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return error_response(exc.status, exc.code, exc.message, exc.headers, exc.trace_id)

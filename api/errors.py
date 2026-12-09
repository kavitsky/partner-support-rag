"""One error shape for everything the API refuses: {"error": {"code", "message", "trace_id"}}, plus the right headers."""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict[str, str] | None = None, trace_id: str | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.headers, self.trace_id = status, code, message, headers or {}, trace_id


def error_response(status: int, code: str, message: str, headers: dict[str, str] | None = None, trace_id: str | None = None) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message, "trace_id": trace_id}}, status_code=status, headers=headers or {},
    )


async def api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return error_response(exc.status, exc.code, exc.message, exc.headers, exc.trace_id)

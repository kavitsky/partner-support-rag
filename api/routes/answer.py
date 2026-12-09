"""POST /v1/answer: the block 2 grounded RAG answer, as JSON."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Header

from api import metrics_helpers
from api.deps import Principal, get_answer_model, get_resources, rate_limited
from api.pipeline import run_answer
from api.resources import Resources
from api.schemas import AnswerRequest, AnswerResponse, ErrorResponse
from obs.trace import Trace

router = APIRouter(prefix="/v1", tags=["answer"])

ERRORS = {
    400: {"model": ErrorResponse, "description": "Blocked by a guardrail"},
    401: {"model": ErrorResponse}, 429: {"model": ErrorResponse, "description": "Rate limit or daily budget; see Retry-After"},
    503: {"model": ErrorResponse, "description": "Model provider down and no earlier answer; see Retry-After"},
}


@router.post("/answer", response_model=AnswerResponse, responses=ERRORS)
async def answer(
    req: AnswerRequest,
    principal: Principal = Depends(rate_limited),
    res: Resources = Depends(get_resources),
    model=Depends(get_answer_model),
    cache_control: str | None = Header(default=None),
) -> dict:
    trace = Trace("answer", principal.key_id)
    started = time.perf_counter()
    async with metrics_helpers.observe("answer", trace, res, started):
        # "Cache-Control: no-cache" skips the cache for this request (read AND write). Budget and rate limit still apply.
        use_cache = "no-cache" not in (cache_control or "").lower()
        return await run_answer(res, model, principal, req, trace, use_cache)

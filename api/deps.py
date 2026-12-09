"""FastAPI dependencies. Routes get everything through Depends(...), so a test replaces one piece with
app.dependency_overrides[get_answer_model] = lambda: fake_model, without a network, a key or a running Redis.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass

from fastapi import Depends, Header, Request, Response

from api.errors import ApiError
from api.resources import Resources
from api.settings import hash_key
from obs import metrics


def get_resources(request: Request) -> Resources:
    return request.app.state.resources


def get_answer_model(res: Resources = Depends(get_resources)):
    """The model the RAG answer uses. Overridden in tests with a fake that never calls the network."""
    return res.answer_model


def get_agent_model(res: Resources = Depends(get_resources)):
    return res.agent_model


@dataclass(frozen=True)
class Principal:
    key_id: str  # who is calling. This, not the key, goes into logs, metrics, Redis keys and traces.


async def get_principal(
    res: Resources = Depends(get_resources), x_api_key: str | None = Header(default=None, description="API key"),
) -> Principal:
    if not x_api_key:
        raise ApiError(401, "missing_api_key", "Send your API key in the X-API-Key header.", {"WWW-Authenticate": "ApiKey"})
    digest = hash_key(x_api_key)
    key_id = next((kid for h, kid in res.settings.api_keys.items() if hmac.compare_digest(h, digest)), None)
    if key_id is None:
        raise ApiError(401, "invalid_api_key", "This API key is not valid.", {"WWW-Authenticate": "ApiKey"})
    return Principal(key_id)


async def rate_limited(
    response: Response, principal: Principal = Depends(get_principal), res: Resources = Depends(get_resources),
) -> Principal:
    """Auth first, then the request limit. Every request counts, cache hits too: the client who loops one question
    is exactly who the limit is for, and a hit still costs a Redis round trip and a slot on the server."""
    r = await res.limiter.hit(principal.key_id)
    headers = {"X-RateLimit-Limit": str(r.limit), "X-RateLimit-Remaining": str(r.remaining)}
    if not r.allowed:
        metrics.RATE_LIMITED.labels("requests").inc()
        raise ApiError(429, "rate_limited", f"More than {r.limit} requests per window. Retry in {r.retry_after_s} s.",
                       {**headers, "Retry-After": str(r.retry_after_s)})
    response.headers.update(headers)
    return principal

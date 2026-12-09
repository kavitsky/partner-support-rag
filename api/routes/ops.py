"""Operations endpoints: liveness, readiness, Prometheus metrics, human approvals."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from api.deps import Principal, get_resources, rate_limited
from api.errors import ApiError
from api.resources import Resources
from api.schemas import ApprovalDecision

router = APIRouter()


@router.get("/healthz", tags=["ops"])
async def healthz() -> dict:
    """Liveness: the process is up. Never touches Redis or the model, so an outage there does not restart the pod."""
    return {"ok": True}


@router.get("/readyz", tags=["ops"])
async def readyz(res: Resources = Depends(get_resources)) -> dict:
    """Readiness: can this instance serve traffic? Redis must answer (limits, cache and jobs depend on it)."""
    try:
        await res.redis.ping()
    except Exception as e:
        raise ApiError(503, "redis_unavailable", f"Redis is not reachable ({type(e).__name__}).") from e
    return {"ok": True}


@router.get("/metrics", tags=["ops"], include_in_schema=False)
async def metrics_endpoint() -> Response:
    """Prometheus scrape target. No API key: in a real deployment it sits on an internal network, not the public one."""
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@router.post("/v1/approvals/{approval_id}", tags=["agent"])
async def decide(
    approval_id: str, body: ApprovalDecision, principal: Principal = Depends(rate_limited), res: Resources = Depends(get_resources),
) -> dict:
    """Approve or reject a side effect the agent asked for. Only an approve runs the tool (api/approvals.py)."""
    out = await res.approvals.decide(approval_id, principal.key_id, body.decision)
    if out is None:
        raise ApiError(404, "approval_not_found", "No pending approval with this id for your API key.")
    return out

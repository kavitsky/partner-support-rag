"""Input and output schemas. FastAPI validates the input against these, so a wrong request gets 422, not a 500."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

# Stripped, 3..1500 characters. A 1 MB "question" is refused before it costs a token or reaches a regex.
Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=1500)]
DocSet = Literal["open_api", "booking_engine"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # an unknown field is a client bug: say so (422) instead of ignoring it


class AnswerRequest(_Strict):
    question: Question
    doc_set: DocSet | None = Field(default=None, description="Search only one documentation set")


class AgentRequest(_Strict):
    question: Question
    # No `autonomy`, `partner_id` or `user_id` here on purpose. What the agent may do and for whom is decided by the
    # server (settings, API key), never by a field the caller or the model can set.


class BatchRequest(_Strict):
    questions: list[Question] = Field(min_length=1)
    kind: Literal["answer", "agent"] = "answer"
    doc_set: DocSet | None = None


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    model: str | None = None


class SourceOut(BaseModel):
    sid: str
    title: str
    section: str
    url: str
    updated_at: str


class AnswerResponse(BaseModel):
    trace_id: str
    status: Literal["answered", "not_in_docs"]
    answer: str
    claims: list[dict]
    sources: list[SourceOut]
    cached: bool = False
    degraded: bool = False  # True: an older cached answer, served because the model provider is down
    usage: Usage = Usage()
    latency_ms: float = 0.0
    stages_ms: dict[str, float] = {}  # total ms per stage of THIS request (guard_in, search, rerank, model, ...)


class ToolCallOut(BaseModel):
    name: str
    status: str
    ms: int


class PendingAction(BaseModel):
    approval_id: str
    tool: str
    args: dict
    expires_in_s: int


class AgentResponse(BaseModel):
    trace_id: str
    answer: str
    stop: str                    # answer, max_steps, max_tokens, max_usd, max_seconds, max_repeats, model_unavailable ...
    steps: int
    tool_calls: list[ToolCallOut]
    pending_actions: list[PendingAction] = []  # side effects waiting for a human (POST /v1/approvals/{id})
    usage: Usage = Usage()
    latency_ms: float = 0.0
    ttft_ms: float | None = None  # time to the first streamed token (only the stream endpoint measures it)
    stages_ms: dict[str, float] = {}


class JobAccepted(BaseModel):
    job_id: str
    status: Literal["queued", "running", "done", "failed", "interrupted"]
    status_url: str


class JobStatus(BaseModel):
    job_id: str
    kind: str
    status: Literal["queued", "running", "done", "failed", "interrupted"]
    total: int
    completed: int
    results: list[dict]
    error: str | None = None
    created_at: float
    updated_at: float


class ApprovalDecision(_Strict):
    decision: Literal["approve", "reject"]


class ErrorBody(BaseModel):
    code: str
    message: str
    trace_id: str | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody

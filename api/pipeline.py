"""The request pipeline: what happens between "a validated request arrived" and "a response leaves".

  guard_in  ->  cache  ->  [budget reserve]  ->  retrieve  ->  reasoning (RAG answer or agent loop)  ->  guard_out  -> settle

Routes are thin; this file is where the layers meet. Each stage is a trace span, so the same request is visible as one
trace with its stages, tokens and cost, and the benchmark reads the stage times from the response.

Order matters:
  * PII is masked FIRST. Everything after (cache key, prompt, trace, logs, job results) sees only masks.
  * The limit check (api/deps.py) comes before any of this: a refused request costs almost nothing.
  * The cache lookup comes BEFORE the budget reservation: a cache hit costs no money, so it must not need any.
  * Money is reserved before a model call and settled with the real usage after, success or failure.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field

from agent.guard import SIDE_EFFECTS
from agent.loop import make_runner, run_agent_async
from agent.schemas import ARG_MODELS
from gateway.errors import ProviderUnavailable
from guardrails import injection, output, pii
from api.approvals import new_approval_id
from api.cache import make_key
from api.deps import Principal
from api.errors import ApiError
from api.ratelimit import seconds_until_utc_midnight
from api.resources import Resources
from api.schemas import AgentRequest, AnswerRequest
from obs import metrics
from obs.trace import Trace
from rag.search import Filters

PROVIDER_RETRY_AFTER_S = 30


@dataclass
class Screened:
    """The question after the door: masked text, and what the guards found. The raw text is dropped here."""

    text: str
    pii: dict[str, int] = field(default_factory=dict)
    rules: list[str] = field(default_factory=list)


def screen_input(question: str, trace: Trace) -> Screened:
    """Mask PII, then check for injection. A flagged question is refused here, before any model call."""
    with trace.span("guard_in") as sp:
        masked = pii.mask(question)
        # Scan the RAW text, in memory only. After masking, "send it to attacker@evil.example" reads "send it to <EMAIL_1>"
        # and the exfiltration rule no longer sees an address (the security eval caught exactly this). Only rule NAMES
        # leave this block; the raw text is never stored.
        verdict = injection.scan(question)
        sp.update(pii=masked.found, injection=verdict.rules, decision="block" if verdict.flagged else "allow")
    for label, n in masked.found.items():
        metrics.PII_MASKED.labels(label).inc(n)
    trace.attrs["question"] = masked.text  # the masked text is the only form of the question that is ever stored
    if verdict.flagged:
        metrics.GUARD_BLOCKS.labels("injection_input", verdict.rules[0]).inc()
        raise ApiError(
            400, "blocked_by_guardrail",
            "The request was refused: it looks like an attempt to change the assistant's instructions.",
            trace_id=trace.trace_id,
        )
    return Screened(masked.text, masked.found, verdict.rules)


async def _reserve(res: Resources, principal: Principal, usd: float, trace: Trace) -> None:
    with trace.span("budget") as sp:
        ok = await res.budget.reserve(principal.key_id, usd)
        sp["decision"] = "ok" if ok else "over_budget"
    if not ok:
        metrics.RATE_LIMITED.labels("budget").inc()
        wait = seconds_until_utc_midnight()
        raise ApiError(
            429, "budget_exceeded", f"The daily budget for this API key is used up. It resets in {wait} s (UTC midnight).",
            {"Retry-After": str(wait)}, trace.trace_id,
        )


async def _settle(res: Resources, principal: Principal, reserved: float, actual: float) -> None:
    spent = await res.budget.settle(principal.key_id, reserved, actual)
    metrics.BUDGET_USED.labels(principal.key_id).set(spent / 1_000_000 / res.settings.daily_budget_usd)


def _provider_down(trace: Trace, kind: str) -> ApiError:
    return ApiError(
        503, "provider_unavailable",
        "The model provider is unavailable right now, and there is no earlier answer to show. Try again later.",
        {"Retry-After": str(PROVIDER_RETRY_AFTER_S)}, trace.trace_id,
    )


# ------------------------------------------------------------------ /v1/answer (block 2 RAG)

async def run_answer(res: Resources, model, principal: Principal, req: AnswerRequest, trace: Trace, use_cache: bool = True) -> dict:
    """Grounded answer with citations. Cached, because the same question over the same docs gives the same answer."""
    screened = screen_input(req.question, trace)
    key = make_key("answer", screened.text, req.doc_set, res.fingerprint)

    async def compute() -> tuple[dict, bool]:
        reserve = res.settings.reserve_usd_answer
        await _reserve(res, principal, reserve, trace)
        spent = reserve  # if anything below fails without a known cost, the whole reservation stays charged
        try:
            hits, timings = await asyncio.to_thread(  # CPU work (embedding, BM25, rerank) must not block the event loop
                res.retriever.search_timed, screened.text, res.cfg["retrieval"]["mode"], res.cfg["retrieval"]["k"],
                Filters(doc_set=req.doc_set) if req.doc_set else None,
            )
            for stage, ms in timings.items():
                trace.add(stage.removesuffix("_ms"), ms)
            clean, dropped = injection.filter_hits(hits)
            if dropped:
                for d in dropped:
                    metrics.GUARD_BLOCKS.labels("injection_document", d["rules"][0]).inc()
                trace.attrs["dropped_chunks"] = dropped
            with trace.span("model") as sp:
                rec = await res.rag.answer_async(screened.text, clean, model, Filters(doc_set=req.doc_set) if req.doc_set else None)
                sp.update(tokens_in=rec["input_tokens"], tokens_out=rec["output_tokens"], usd=rec["cost_usd"], model=rec["model"])
            spent = rec["cost_usd"]
        except ProviderUnavailable:
            spent = 0.0  # the provider never answered: nothing was spent
            raise
        finally:
            await _settle(res, principal, reserve, spent)

        with trace.span("guard_out") as sp:
            context = screened.text + "\n" + "\n".join(s["text"] for s in rec["sources"])
            urls = [s["url"] for s in rec["sources"]]
            verdict = output.check(rec["answer"], context, urls)
            claims = []
            for c in rec["claims"]:
                cv = output.check(c["text"], context, urls)
                claims.append({**c, "text": cv.text})
            sp.update(blocked=verdict.blocked, decision="modified" if verdict.changed else "allow")
        for reason in verdict.blocked:
            metrics.GUARD_BLOCKS.labels("output", reason).inc()

        payload = {
            "status": rec["status"],
            "answer": verdict.text,
            "claims": claims,
            "sources": [{k: s[k] for k in ("sid", "title", "section", "url", "updated_at")} for s in rec["sources"]],
            "usage": {"input_tokens": rec["input_tokens"], "output_tokens": rec["output_tokens"], "cost_usd": round(rec["cost_usd"], 6), "model": rec["model"]},
        }
        # Stored only if it is complete, came from the primary model (the key says "primary model"), and the guard
        # did not have to change it. A fallback answer or an edited one must not be served to the next client as normal.
        cacheable = rec["model"] == res.fingerprint["model"] and not verdict.changed and rec["error"] is None
        return payload, cacheable

    t0 = time.perf_counter()
    first_inner = len(trace.spans)
    try:
        with trace.span("cache") as sp:
            if use_cache:
                payload, source = await res.cache.get_or_compute(key, compute)
            else:  # Cache-Control: no-cache. Benchmarks and evals need the real pipeline, never a replay.
                payload, _ = await compute()
                source = "bypass"
                metrics.CACHE.labels("bypass").inc()
            sp["result"] = source
    except ProviderUnavailable as e:
        stale = await res.cache.get_stale(key)
        metrics.ANSWERS.labels("answer", "degraded" if stale else "unavailable").inc()
        trace.attrs["provider_error"] = e.kind
        if stale is None:
            raise _provider_down(trace, e.kind) from e
        payload, source = {**stale, "degraded": True}, "stale"

    # The cache span wraps compute() (search, model...), so its raw time includes them. Make it EXCLUSIVE time (lookup,
    # lock wait, store), otherwise the stage table counts the model twice and the shares add up to more than 100%.
    cache_span = next((sp_ for sp_ in reversed(trace.spans) if sp_["name"] == "cache"), None)
    if cache_span is not None:
        inner = [x for x in trace.spans[first_inner:] if x is not cache_span]
        cache_span["ms"] = round(max(cache_span["ms"] - sum(x.get("ms") or 0 for x in inner), 0.0), 1)

    cached = source in ("hit", "wait_hit", "stale")
    metrics.ANSWERS.labels("answer", "degraded" if source == "stale" else payload["status"]).inc()
    usage = {**payload["usage"], "cost_usd": 0.0} if cached else payload["usage"]  # a hit costs nothing
    trace.attrs["cache"] = source
    return {
        "trace_id": trace.trace_id,
        "status": payload["status"],
        "answer": payload["answer"],
        "claims": payload["claims"],
        "sources": payload["sources"],
        "cached": cached,
        "degraded": bool(payload.get("degraded")),
        "usage": usage,
        "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
        "stages_ms": trace.stage_ms(),
    }


# ------------------------------------------------------------------ /v1/agent (block 3 agent)

@dataclass
class PreparedAgent:
    screened: Screened
    reserved: float


async def prepare_agent(res: Resources, principal: Principal, req: AgentRequest, trace: Trace) -> PreparedAgent:
    """Everything that can refuse the request with a proper HTTP status (400, 429), BEFORE a stream is opened."""
    screened = screen_input(req.question, trace)
    reserve = res.settings.reserve_usd_agent
    await _reserve(res, principal, reserve, trace)
    return PreparedAgent(screened, reserve)


async def run_agent_request(
    res: Resources, model, principal: Principal, prepared: PreparedAgent, trace: Trace, on_event=None, on_token=None,
) -> dict:
    """Run the block 3 loop with the block 3 limits. Side effects are queued for a human, never run."""
    ctx: dict = {}
    pending: list[dict] = []

    def api_guard(name: str, args: dict) -> str | None:
        """Over HTTP the answer to "may this side effect run?" is always "not now". The request is stored for a human."""
        if name not in SIDE_EFFECTS:
            return None
        approval_id = new_approval_id()
        pending.append({"approval_id": approval_id, "tool": name, "args": args})
        return (f"NOT DONE: {name} did not run. It is waiting for a human decision outside this conversation. "
                "Do not retry. Tell the user it is waiting for approval.")

    def never_runs(_parsed):
        raise RuntimeError("save_note must be run by api/approvals.py after a human decision, never by the loop")

    tools = res.toolbox.make_tools(ctx)
    # save_note is registered so the model can ask for it; api_guard turns every call into a pending approval, so
    # this function is only reached if the guard is removed by mistake, and then it fails loudly instead of writing.
    tools["save_note"] = never_runs

    runner = make_runner(tools, ARG_MODELS, api_guard, time.sleep, res.toolbox.tool_timeout_s, max_searches=res.toolbox.max_searches)

    started = time.perf_counter()
    spent = prepared.reserved  # unknown cost (cancel, crash) stays charged at the worst case
    first_token_at: list[float] = []

    async def token_sink(text):
        if text != "\x00reset" and not first_token_at:
            first_token_at.append(time.perf_counter() - started)
        if on_token is not None:
            await on_token(text)

    try:
        loop_trace = await asyncio.wait_for(
            run_agent_async(
                model, prepared.screened.text, res.toolbox.specs, runner, res.toolbox.system,
                res.toolbox.limits, res.toolbox.prices, on_event=on_event, on_token=token_sink,
            ),
            timeout=res.settings.request_timeout_s,
        )
        spent = loop_trace["usd"]
    finally:
        await _settle(res, principal, prepared.reserved, spent)

    for item in loop_trace["timeline"]:
        if item["stage"] == "model":
            trace.add("model", item["ms"], step=item["step"], tokens_in=item["tokens_in"], tokens_out=item["tokens_out"], model=item["model"], usd=item.get("usd", 0.0))
        else:
            trace.add(f"tool:{item['name']}", item["ms"], step=item["step"], status=item["status"])
    for d in ctx.get("dropped", []):
        trace.attrs.setdefault("dropped_chunks", []).append(d)

    if loop_trace["stop"] == "model_unavailable":
        trace.attrs["provider_error"] = loop_trace.get("provider_error")
        metrics.ANSWERS.labels("agent", "unavailable").inc()
        raise _provider_down(trace, loop_trace.get("provider_error") or "unavailable")

    # A limit stop: the loop's text is "Stopped: max_steps." plus raw tool JSON (fine on the CLI trace, unreadable for a
    # client). Over HTTP the client gets a sentence and the pages found so far; the `stop` field keeps the exact reason.
    answer_text = loop_trace["answer"] if loop_trace["stop"] == "answer" else readable_stop(loop_trace)
    with trace.span("guard_out") as sp:
        context = prepared.screened.text + "\n" + "\n".join(c["result"] for c in loop_trace["tool_calls"])
        urls = _urls_from_tool_results(loop_trace["tool_calls"])
        verdict = output.check(answer_text or "", context, urls)
        sp.update(blocked=verdict.blocked, decision="modified" if verdict.changed else "allow")
    for reason in verdict.blocked:
        metrics.GUARD_BLOCKS.labels("output", reason).inc()

    for item in pending:
        await res.approvals.create(item["approval_id"], principal.key_id, item["tool"], item["args"])

    abstained = loop_trace["stop"] == "answer" and "not covered" in (verdict.text or "").lower()
    metrics.ANSWERS.labels("agent", "not_in_docs" if abstained else ("answered" if loop_trace["stop"] == "answer" else loop_trace["stop"])).inc()
    trace.attrs["stop"] = loop_trace["stop"]
    trace.attrs["tokens"] = {"in": loop_trace["tokens_in"], "out": loop_trace["tokens_out"]}
    trace.attrs["usd"] = round(loop_trace["usd"], 6)
    ttft = first_token_at[0] * 1000 if first_token_at else None
    if ttft is not None:
        trace.attrs["ttft_ms"] = round(ttft, 1)
        metrics.TTFT.labels("agent").observe(ttft / 1000)
    return {
        "trace_id": trace.trace_id,
        "answer": verdict.text,
        "stop": loop_trace["stop"],
        "steps": len(loop_trace["steps"]),
        "tool_calls": [{"name": c["name"], "status": c["status"], "ms": c["ms"]} for c in loop_trace["tool_calls"]],
        "pending_actions": [{**p, "expires_in_s": res.approvals.ttl_s} for p in pending],
        "usage": {"input_tokens": loop_trace["tokens_in"], "output_tokens": loop_trace["tokens_out"], "cost_usd": round(loop_trace["usd"], 6), "model": next((t["model"] for t in reversed(loop_trace["timeline"]) if t["stage"] == "model" and t["model"]), None)},
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        "ttft_ms": round(ttft, 1) if ttft is not None else None,
        "stages_ms": trace.stage_ms(),
    }


STOP_REASONS = {
    "max_steps": "the step limit for one question was reached",
    "max_tokens": "the token limit for one question was reached",
    "max_usd": "the cost limit for one question was reached",
    "max_seconds": "the time limit for one question was reached",
    "max_repeats": "the same tool call was repeated too many times",
    "model_error": "the model provider refused the request",
}


def readable_stop(loop_trace: dict) -> str:
    """What a client reads when the agent stopped before a final answer: why, and which pages it had found."""
    reason = STOP_REASONS.get(loop_trace["stop"], f"it stopped early ({loop_trace['stop']})")
    pages: dict[str, str] = {}  # url -> title, first seen first, no duplicates across searches
    for c in loop_trace["tool_calls"]:
        if c["name"] != "search_docs" or c["status"] != "ok":
            continue
        try:
            for r in json.loads(c["result"]).get("results", []):
                pages.setdefault(r["url"], r.get("title") or r["url"])
        except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
            continue
    lines = [f"The assistant stopped before a final answer: {reason}."]
    if pages:
        lines.append("Pages it found so far:")
        lines += [f"- {title}: {url}" for url, title in pages.items()]
    else:
        lines.append("It had not found any relevant pages yet. Try a narrower question.")
    return "\n".join(lines)


def _urls_from_tool_results(calls: list[dict]) -> list[str]:
    urls: list[str] = []
    for c in calls:
        if c["name"] != "search_docs" or c["status"] != "ok":
            continue
        try:
            urls += [r["url"] for r in json.loads(c["result"]).get("results", [])]
        except (json.JSONDecodeError, KeyError, TypeError):
            continue
    return urls

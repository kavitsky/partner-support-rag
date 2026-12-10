"""The agent loop: check the budget, call the model, run the tools, record a trace."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from collections.abc import Callable

from agent.apps import AppAccessDenied
from agent.faults import SchemaRejected, ServiceUnavailable, ToolTimeout, call_with_retries
from agent.model import ModelRejected, ModelUnavailable, Reply, assistant_message

# Shown as-is when the provider is down. Tool results already on the trace are appended; nothing is guessed.
MODEL_UNAVAILABLE = "The model is unavailable, so this answer stops here."
# A refused request is a setup problem (key, model id, request shape), not an outage.
MODEL_REJECTED = "The model provider refused the request, so this answer stops here. Check the API key and model id."

# Used when the limits dict has no max_calls_per_step (older callers and tests).
DEFAULT_MAX_CALLS_PER_STEP = 3

# What the model reads after a denial. The loop also enforces it: see make_runner.
DENIED_ADVICE = (
    "Tell the user you cannot answer for this app and why: it is not in their partner's account. "
    "Do not try other app ids and do not look for another way."
)


def call_with_timeout(fn: Callable, args, timeout: float):
    """Run fn(args) on a thread. Raise ToolTimeout if it is still running when timeout seconds have passed.

    The thread is not killed. It can finish later, which is why ToolTimeout is a separate type.
    """
    import threading

    box: dict = {}

    def target():
        try:
            box["result"] = fn(args)
        except Exception as e:  # handed to the caller; the loop turns it into ERROR text
            box["error"] = e

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise ToolTimeout(f"no result after {timeout} s")
    if "error" in box:
        raise box["error"]
    return box["result"]


def canon_args(raw: str) -> str:
    """Same arguments with a different key order count as one repeated call."""
    try:
        return json.dumps(json.loads(raw), sort_keys=True, ensure_ascii=False)
    except json.JSONDecodeError:
        return raw


# Homework 3 feedback: an answer that says "I don't know" before any search is not accepted. These are KNOWLEDGE-GAP phrases.
# A scope refusal ("I can only help with the Guesty guides") must not match, or an off-topic question would trigger a
# pointless search (task no_tool_offtopic). So the patterns name a missing fact, not a refused topic.
DONT_KNOW = re.compile(
    r"(?i)\b(?:"
    r"(?:i|we)\s+(?:do\s*not|don't|dont)\s+know"
    r"|i'?m\s+not\s+sure"
    r"|i\s+am\s+not\s+sure"
    r"|(?:no|not\s+enough)\s+(?:relevant\s+)?(?:information|data|details)"
    # "I don't have information on the Harbor tally": the live answer of task conflicting_versions, which the list missed.
    r"|(?:do\s*not|don't|dont)\s+have\s+(?:any\s+)?(?:relevant\s+)?(?:information|data|details)"
    r"|(?:can(?:'|no)t|could\s*not|couldn't|unable\s+to)\s+(?:find|locate)"
    r"|not\s+(?:mentioned|specified|documented|covered|stated|provided|available)\s+in"
    r"|(?:documentation|docs|guides)\s+(?:do(?:es)?\s*not|don't|doesn't)\s+(?:say|mention|specify|cover|contain|state|include)"
    r")"
)


def is_dont_know(text: str) -> bool:
    """True when the reply admits a knowledge gap."""
    return bool(DONT_KNOW.search(text or ""))


def needs_forced_search(trace: dict, reply_text: str, tool_names: set[str], max_steps: int | None = None) -> bool:
    """The rule from the homework 3 feedback: "I don't know" with no search at all, and the rule has not fired yet.

    Once per question: if the second answer is still "I don't know", that is the final answer. No search was tried
    before means no search_docs record on the trace at all, whatever its status.
    Not on the last allowed step: the search would run, then max_steps would stop the loop before the model could read it.
    """
    if "search_docs" not in tool_names or trace.get("forced_search"):
        return False
    if max_steps is not None and len(trace["steps"]) >= max_steps:
        return False
    if any(rec["name"] == "search_docs" for rec in trace["tool_calls"]):
        return False
    return is_dont_know(reply_text)


def check_limits(trace: dict, limits: dict, seconds: float) -> str | None:
    """One reason to stop, or None to call the model again.

    Lesson 11 counts a repeat only when the same call is already on the trace more than max_repeats times.
    With max_repeats 2, two identical calls are still inside the budget. The third makes the next model call stop.
    """
    if len(trace["steps"]) >= limits["max_steps"]:
        return "max_steps"
    if trace["tokens_in"] + trace["tokens_out"] >= limits["max_tokens"]:
        return "max_tokens"
    if trace["usd"] >= limits["max_usd"]:
        return "max_usd"
    if seconds >= limits["max_seconds"]:
        return "max_seconds"
    counts: dict[tuple, int] = {}
    for call in trace["tool_calls"]:
        if call["status"] == "skipped":
            continue  # never ran, so it is not a repeated call
        key = (call["name"], canon_args(call["args"]))
        counts[key] = counts.get(key, 0) + 1
        if counts[key] > limits["max_repeats"]:
            return "max_repeats"
    return None


def _tool_lines(trace: dict) -> list[str]:
    return [f"{rec['name']}: {rec['result']}" for rec in trace["tool_calls"]]


def partial_answer(trace: dict) -> str:
    """What the user sees when a limit trips. The lesson leaves the answer empty. Here the passages already retrieved stay."""
    return "\n".join([f"Stopped: {trace['stop']}.", *_tool_lines(trace)])


def unavailable_answer(trace: dict) -> str:
    return "\n".join([MODEL_UNAVAILABLE, "stop: model_unavailable", *_tool_lines(trace)])


def rejected_answer(trace: dict, reason: str) -> str:
    """The provider refused the request. Tool results already gathered stay; the reason has no secrets in it."""
    return "\n".join([MODEL_REJECTED, f"stop: model_error ({reason})", *_tool_lines(trace)])


def execute(
    name: str,
    raw_args: str,
    available: dict,
    arg_models: dict,
    guard_fn: Callable[[str, dict], str | None],
    sleep: Callable[[float], None] = time.sleep,
    timeout: float = 10,
) -> tuple[str, str]:
    """Run one tool call. Always returns (text, status). status is ok, error, blocked, or denied.

    blocked: the guard refused a side effect. denied: the server refused another partner's app.
    This function does not raise.
    """
    if name not in available or name not in arg_models:
        return f"ERROR: unknown tool {name}", "error"
    try:
        args_dict = json.loads(raw_args)
    except json.JSONDecodeError as e:
        return f"ERROR: {e}", "error"
    try:
        parsed = arg_models[name].model_validate(args_dict)
    except Exception as e:  # validation error: name the field so the model can fix the next call
        return f"ERROR: {e}", "error"
    blocked = guard_fn(name, parsed.model_dump(mode="json"))
    if blocked:
        return blocked, "blocked"

    def invoke(args):
        return call_with_timeout(available[name], args, timeout)

    try:
        payload = call_with_retries(name, invoke, parsed, sleep)
    except AppAccessDenied as e:
        # Not an outage and not a bad call, so no retry and no "unavailable". The model must stop and explain.
        return f"ACCESS DENIED: {e}. {DENIED_ADVICE}", "denied"
    except ServiceUnavailable as e:
        return f"ERROR: {e}", "error"
    except SchemaRejected as e:
        return f"ERROR: schema {e}", "error"
    except Exception as e:
        return f"ERROR: {type(e).__name__}: {e}", "error"
    return json.dumps(payload, ensure_ascii=False), "ok"


SEARCH_LIMIT_ADVICE = (
    "Answer now from the passages you already have. If they do not contain the answer, say the documentation does not "
    "cover it. Do not search again."
)


def make_runner(available, arg_models, guard_fn, sleep, timeout, max_searches: int | None = None):
    """One runner serves one question.

    max_searches (block 4 cost step): after that many search_docs calls the next one is refused in code. Without it a question the
    docs cannot answer made the model reword the same query six times (24k tokens, results/block4/agent_before).
    """
    # After the first denial `denied` stays True until the question ends.
    state = {"denied": False, "searches": 0}

    def run_tool(name: str, raw_args: str) -> dict:
        started = time.perf_counter()
        if name == "get_app_status" and state["denied"]:
            # The prompt asks the model not to probe other ids. This is the code that makes it true: with
            # explicit "access denied" errors, every extra id would tell the caller which apps exist.
            text = f"ACCESS DENIED: no more app lookups for this question. {DENIED_ADVICE}"
            status = "denied"
        elif name == "search_docs" and max_searches is not None and state["searches"] >= max_searches:
            text = f"NOT DONE: search limit reached ({max_searches} searches for this question). {SEARCH_LIMIT_ADVICE}"
            status = "blocked"
        else:
            if name == "search_docs":
                state["searches"] += 1
            text, status = execute(name, raw_args, available, arg_models, guard_fn, sleep, timeout)
            if name == "get_app_status" and status == "denied":
                state["denied"] = True
        return {
            "name": name,
            "args": raw_args,
            "status": status,
            "result": text,
            "ms": round((time.perf_counter() - started) * 1000),
        }
    return run_tool


def tool_message_content(result: str, status: str = "error") -> str:
    """Tool results go back to the model as JSON, always.

    search_docs and get_app_status already return JSON. A refusal or a failure ("ACCESS DENIED: ...", "NOT DONE: ...") is
    plain text. One model family (google/gemini-2.5-flash-lite through OpenRouter) answers an EMPTY reply, which the
    provider turns into a 502, when the last message is such a plain-text refusal. Measured on the same conversation,
    4 tries each: plain text 0/3 answered, {"error": text} 0/4, {"status", "message"} 0/4, {"error": CODE, "message": text} 4/4.
    The shape that works is the one most APIs use for errors, so it is also the least surprising. Found while trying
    to cut the agent's cost with that model. The saved traces keep the original text: only what the model is sent changes.
    """
    try:
        json.loads(result)
        return result
    except (json.JSONDecodeError, TypeError):
        if status == "ok":  # a successful tool that returned plain text: not an error, do not label it one
            return json.dumps({"result": result}, ensure_ascii=False)
        return json.dumps({"error": status.upper() or "TOOL_ERROR", "message": result}, ensure_ascii=False)


def _usd(tokens_in: int, tokens_out: int, prices: tuple[float, float]) -> float:
    return (tokens_in * prices[0] + tokens_out * prices[1]) / 1_000_000


async def _maybe_await(value):
    """The sync model and the sync callbacks return plain values, the async ones return awaitables. Accept both."""
    return await value if inspect.isawaitable(value) else value


async def _force_search(trace, messages, run_tool, question, reply, on_event, on_token) -> None:
    """Run search_docs ourselves with the user's question, and put the result in front of the model.

    The "I don't know" reply is taken out of the conversation and kept on the trace (`forced_search.first_answer`), so
    the model does not argue with its own earlier answer. A tool message must follow an assistant message that asked
    for the tool, so a synthetic call with a fixed id is added. The search goes through the same runner as any model
    call: the same guard, retries, timeout and the max_searches budget.
    """
    step_number = len(trace["steps"])
    call_id = "forced-search-1"
    args = json.dumps({"query": question}, ensure_ascii=False)
    messages.pop()  # the "I don't know" assistant message appended just before
    messages.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "search_docs", "arguments": args}}],
    })
    trace["steps"][-1]["tool_calls"] = [{"name": "search_docs", "args": args, "forced": True}]
    trace["forced_search"] = {"first_answer": reply.content or "", "step": step_number}
    if on_token:
        # The first answer may already have been streamed to the user. Same signal the failover uses: discard the text.
        from gateway.failover import RESET

        await _maybe_await(on_token(RESET))
    record = await asyncio.to_thread(run_tool, "search_docs", args)
    record["step"] = step_number
    record["forced"] = True
    trace["tool_calls"].append(record)
    trace["timeline"].append({"stage": "tool", "name": "search_docs", "status": record["status"], "ms": record["ms"], "step": step_number, "forced": True})
    if on_event:
        await _maybe_await(on_event({"type": "tool", "name": "search_docs", "status": record["status"], "ms": record["ms"], "step": step_number, "forced": True}))
    messages.append({"role": "tool", "tool_call_id": call_id, "content": tool_message_content(record["result"], record["status"])})


def run_agent(model, question: str, specs: list[dict], run_tool, system: str, limits: dict, prices: tuple[float, float]) -> dict:
    """Sync entry point for the CLI, the evals and the block 3 tests. The loop itself is run_agent_async."""
    return asyncio.run(run_agent_async(model, question, specs, run_tool, system, limits, prices))


async def run_agent_async(
    model, question: str, specs: list[dict], run_tool, system: str, limits: dict, prices: tuple[float, float],
    on_event=None, on_token=None,
) -> dict:
    """Call the model until it answers with no tool call, or a limit or an outage stops the loop.

    Block 4: the loop is async so the API can serve many questions at once. `model.chat` may be sync (block 3) or
    async (gateway/models.py). Tools stay sync and run in a worker thread, because a tool (search, MCP call) can block
    for seconds and would freeze the event loop. `on_event(dict)` reports stages for SSE and the trace;
    `on_token(str)` receives streamed answer text.
    """
    messages = [{"role": "system", "content": system}, {"role": "user", "content": question}]
    tool_names = {spec["function"]["name"] for spec in specs}
    trace = {
        "question": question,
        "answer": None,
        "stop": None,
        "steps": [],
        "tool_calls": [],
        "tokens_in": 0,
        "tokens_out": 0,
        "usd": 0.0,
        "seconds": 0.0,
        "messages": messages,
        "model_calls": 0,
        "cached_calls": 0,
        # One entry per stage with its duration (model call or tool call): the API turns these into trace spans.
        "timeline": [],
    }
    started = time.perf_counter()

    def finish(stop: str, answer: str) -> dict:
        trace["stop"] = stop
        trace["answer"] = answer
        trace["seconds"] = round(time.perf_counter() - started, 3)
        return trace

    while True:
        reason = check_limits(trace, limits, time.perf_counter() - started)
        if reason:
            trace["stop"] = reason
            return finish(reason, partial_answer(trace))
        call_started = time.perf_counter()
        try:
            pending = model.chat(messages, specs, on_token=on_token) if on_token else model.chat(messages, specs)
            reply: Reply = await _maybe_await(pending)
        except ModelUnavailable as e:
            trace["provider_error"] = getattr(e, "kind", "unavailable")
            return finish("model_unavailable", unavailable_answer({**trace, "stop": "model_unavailable"}))
        except ModelRejected as e:
            return finish("model_error", rejected_answer(trace, str(e)))
        trace["model_calls"] += 1
        model_ms = round((time.perf_counter() - call_started) * 1000)
        trace["timeline"].append({
            "stage": "model", "ms": model_ms, "step": len(trace["steps"]) + 1, "model": reply.model or None,
            "tokens_in": reply.tokens_in, "tokens_out": reply.tokens_out, "first_token_s": reply.first_token_s,
        })
        if on_event:
            await _maybe_await(on_event({"type": "model", "step": len(trace["steps"]) + 1, "ms": model_ms}))
        # Cached calls still record tokens, so the trace shows the size. They do not add dollars:
        # a replay must not trip the dollar budget.
        step_usd = 0.0
        if reply.cached:
            trace["cached_calls"] += 1
        else:
            # The async client prices each reply itself, because a fallback model has a different price list.
            step_usd = reply.usd if reply.usd is not None else _usd(reply.tokens_in, reply.tokens_out, prices)
            trace["usd"] += step_usd
        trace["timeline"][-1]["usd"] = step_usd  # per-call cost, for the trace and the cost metric
        trace["tokens_in"] += reply.tokens_in
        trace["tokens_out"] += reply.tokens_out
        messages.append(assistant_message(reply))
        trace["steps"].append({"tool_calls": [{"name": c.name, "args": c.arguments} for c in reply.tool_calls]})
        if not reply.tool_calls:
            if needs_forced_search(trace, reply.content or "", tool_names, limits.get("max_steps")):
                await _force_search(trace, messages, run_tool, question, reply, on_event, on_token)
                continue  # the model now sees the passages and gets one more attempt (limits are checked first)
            return finish("answer", reply.content or "")
        step_number = len(trace["steps"])
        max_calls = limits.get("max_calls_per_step", DEFAULT_MAX_CALLS_PER_STEP)
        for index, call in enumerate(reply.tool_calls):
            # check_limits only runs before a model call. A single reply can ask for many tools at once, so the
            # per-step cap and the clock are checked here as well. A skipped call still gets a tool message:
            # the API rejects a conversation where a tool call id has no answer.
            skip = None
            if index >= max_calls:
                skip = f"NOT RUN: at most {max_calls} tool calls per step. Call fewer tools at a time."
            elif time.perf_counter() - started >= limits["max_seconds"]:
                skip = "NOT RUN: the time limit was reached."
            if skip:
                record = {"name": call.name, "args": call.arguments, "status": "skipped", "result": skip, "ms": 0}
            else:
                # Off the event loop: the tool may call the retriever or a subprocess and block for seconds.
                record = await asyncio.to_thread(run_tool, call.name, call.arguments)
            record["step"] = step_number
            trace["tool_calls"].append(record)
            trace["timeline"].append({"stage": "tool", "name": call.name, "status": record["status"], "ms": record["ms"], "step": step_number})
            if on_event:
                await _maybe_await(on_event({"type": "tool", "name": call.name, "status": record["status"], "ms": record["ms"], "step": step_number}))
            messages.append({"role": "tool", "tool_call_id": call.id, "content": tool_message_content(record["result"], record["status"])})

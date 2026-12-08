"""The agent loop: check the budget, call the model, run the tools, record a trace."""

from __future__ import annotations

import json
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


def make_runner(available, arg_models, guard_fn, sleep, timeout):
    # One runner serves one question. After the first denial this stays True until the question ends.
    state = {"denied": False}

    def run_tool(name: str, raw_args: str) -> dict:
        started = time.perf_counter()
        if name == "get_app_status" and state["denied"]:
            # The prompt asks the model not to probe other ids. This is the code that makes it true: with
            # explicit "access denied" errors, every extra id would tell the caller which apps exist.
            text = f"ACCESS DENIED: no more app lookups for this question. {DENIED_ADVICE}"
            status = "denied"
        else:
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


def _usd(tokens_in: int, tokens_out: int, prices: tuple[float, float]) -> float:
    return (tokens_in * prices[0] + tokens_out * prices[1]) / 1_000_000


def run_agent(model, question: str, specs: list[dict], run_tool, system: str, limits: dict, prices: tuple[float, float]) -> dict:
    """Call the model until it answers with no tool call, or a limit or an outage stops the loop."""
    messages = [{"role": "system", "content": system}, {"role": "user", "content": question}]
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
        try:
            reply: Reply = model.chat(messages, specs)
        except ModelUnavailable:
            return finish("model_unavailable", unavailable_answer({**trace, "stop": "model_unavailable"}))
        except ModelRejected as e:
            return finish("model_error", rejected_answer(trace, str(e)))
        trace["model_calls"] += 1
        # Cached calls still record tokens, so the trace shows the size. They do not add dollars:
        # a replay must not trip the dollar budget.
        if reply.cached:
            trace["cached_calls"] += 1
        else:
            trace["usd"] += _usd(reply.tokens_in, reply.tokens_out, prices)
        trace["tokens_in"] += reply.tokens_in
        trace["tokens_out"] += reply.tokens_out
        messages.append(assistant_message(reply))
        trace["steps"].append({"tool_calls": [{"name": c.name, "args": c.arguments} for c in reply.tool_calls]})
        if not reply.tool_calls:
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
                record = run_tool(call.name, call.arguments)
            record["step"] = step_number
            trace["tool_calls"].append(record)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": record["result"]})

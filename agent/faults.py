"""FAULTS forces a tool to fail so retry behavior can be tested without breaking search.

FAULTS=timeout or FAULTS=503 raises. FAULTS=schema returns a dict with the wrong fields.
search_docs and get_app_status are tried 3 times. save_note is tried once: a retry could write a second note.
"""

from __future__ import annotations

import os
from collections.abc import Callable

from pydantic import ValidationError

from agent.schemas import validate_output

# Read-only tools are safe to repeat. save_note stays off this set: a retry could write a second note.
READ_ONLY_RETRY = frozenset({"search_docs", "get_app_status"})
MAX_ATTEMPTS = 3
# Fixed waits so an offline test can see the schedule. The model retry in agent/model.py keeps its own jitter.
BACKOFF_S = (0.5, 1.0)


class ServiceUnavailable(Exception):
    """The retries are used up, or a side effect failed on its single attempt."""


class ToolTimeout(TimeoutError):
    """A tool really ran past its time limit (agent/loop.py, call_with_timeout).

    The worker thread cannot be killed, so the tool may still finish after we stopped waiting. That matters
    for a side effect: a note could be written after the user was told it failed. FAULTS=timeout raises a plain
    TimeoutError instead, because the injected fault fires before the tool starts and nothing is ever written.
    """


class SchemaRejected(Exception):
    """The tool result does not match the output model, including after read-only retries."""


def apply_fault(fn: Callable, args):
    """Fail before fn when FAULTS is set, so an injected fault never runs the tool.

    This covers the injected fault only. A real timeout is different: see ToolTimeout and the end of
    call_with_retries.
    """
    fault = os.environ.get("FAULTS", "").strip()
    if fault == "timeout":
        raise TimeoutError("FAULTS=timeout")
    if fault == "503":
        raise RuntimeError("503")
    if fault == "schema":
        return {"renamed_field": True}
    return fn(args)


def call_with_retries(name: str, fn: Callable, args, sleep: Callable[[float], None]) -> dict:
    """Run fn, check the result shape, and retry only the read-only tools."""
    attempts = MAX_ATTEMPTS if name in READ_ONLY_RETRY else 1
    last: Exception | None = None
    for i in range(attempts):
        try:
            payload = apply_fault(fn, args)
            return validate_output(name, payload)
        except TimeoutError as e:
            last = e
        except RuntimeError as e:
            if "503" not in str(e):
                raise
            last = e
        except ValidationError as e:
            last = e
        if i + 1 < attempts:
            sleep(BACKOFF_S[i] if i < len(BACKOFF_S) else BACKOFF_S[-1])
    if isinstance(last, ValidationError):
        raise SchemaRejected(str(last))
    if name not in READ_ONLY_RETRY and isinstance(last, ToolTimeout):
        # The note may still be written by the thread we gave up on. Say that, instead of "failed".
        raise ServiceUnavailable(
            f"{name} timed out and may still have finished, so the outcome is unknown. Do not call it again. "
            "Tell the user the result is unknown."
        )
    raise ServiceUnavailable(f"service unavailable after {attempts} attempts")

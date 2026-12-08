"""Decide in code whether a side effect may run. The prompt can ask; this function allows."""

from __future__ import annotations

from collections.abc import Callable

# Tools that change something outside the conversation. search_docs is not in this set.
SIDE_EFFECTS = frozenset({"save_note"})


def guard(name: str, args: dict, autonomy: str, confirm: Callable[[str, dict], bool]) -> str | None:
    """Return None to allow the tool. Return a NOT DONE message to stop it before it runs.

    read_only never asks. confirm asks, and the tool runs only when confirm returns True.
    auto runs the side effect without asking. Eval tasks later pass a scripted confirm.
    """
    if name not in SIDE_EFFECTS:
        return None
    if autonomy == "auto":
        return None
    if autonomy == "read_only":
        return f"NOT DONE: {name} did not run. read_only blocks side effects. Do not retry."
    if autonomy == "confirm" and confirm(name, args):
        return None
    return f"NOT DONE: {name} did not run. The user did not confirm. Do not retry."

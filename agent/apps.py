"""Invented app rows for the local registry. The MCP server decides which partner may see a row."""

from __future__ import annotations

import json
from pathlib import Path


class AppNotFound(Exception):
    """No app has this id."""


class AppAccessDenied(Exception):
    """The app exists, but it belongs to another partner."""


def load_apps(path: Path) -> list[dict]:
    """Read the committed registry. Tests pass the list into lookup_app and skip the process."""
    return json.loads(path.read_text(encoding="utf-8"))


def lookup_app(app_id: str, partner_id: str, rows: list[dict]) -> dict:
    """Return one visible row. partner_id is the server's environment value, not a model argument.

    DESIGN DECISION: an unknown app and another partner's app give two different errors.

    The homework asks for an explicit "no access" answer, so the agent can tell the user why it cannot
    answer and not look for a way around it. The original plan used one merged "not found" message
    instead. The merged form is the safer production design: GitHub answers 404 for a private repo for
    this reason, because "403 access denied" tells a caller that the id exists in someone else's account.

    We chose the explicit form anyway, and the cost is known and accepted:
    - A caller can tell "exists, but not yours" from "does not exist". The rows here are invented, so
      nothing real leaks. In a real registry this would be an enumeration oracle.
    - To limit that, the loop (agent/loop.py, make_runner) stops all further get_app_status calls after
      the first denial, so the model cannot probe other ids.
    The returned dict leaves partner_id out.
    """
    row = next((item for item in rows if item["app_id"] == app_id), None)
    if row is None:
        raise AppNotFound(f"app {app_id} not found")
    if row["partner_id"] != partner_id:
        raise AppAccessDenied(f"access denied: your partner has no access to app {app_id}")
    return {"app_id": row["app_id"], "name": row["name"], "status": row["status"]}

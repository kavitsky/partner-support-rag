"""Local MCP server for get_app_status.

The host starts this process and sets PARTNER_ID in the environment. Stdout is the
protocol, so this file does not print.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from agent.apps import AppAccessDenied, AppNotFound, load_apps, lookup_app
from agent.schemas import APP_ID

ROOT = Path(__file__).resolve().parent.parent
APPS = load_apps(ROOT / "data" / "apps.json")

server = MCPServer("partner-apps")


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_app_status(app_id: Annotated[str, Field(pattern=APP_ID)]) -> dict:
    """Look up one app for the partner named by the PARTNER_ID environment variable.

    The caller cannot pass a partner id. An unknown app raises "not found". Another
    partner's app raises "access denied" (see agent/apps.py for why these differ).
    """
    # Read at call time. The host fixed this value when it started the process.
    partner_id = os.environ.get("PARTNER_ID", "").strip()
    if not partner_id:
        raise ToolError("PARTNER_ID is not set")
    try:
        return lookup_app(app_id, partner_id, APPS)
    except (AppNotFound, AppAccessDenied) as exc:
        raise ToolError(str(exc)) from exc


if __name__ == "__main__":
    server.run()

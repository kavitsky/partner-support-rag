"""Start the app-status server and expose one synchronous function to the agent loop.

The MCP client is async. The loop calls ordinary functions, so one background task
owns the connection. Entering and leaving that connection has to happen on the
same task. The agent loop itself stays unchanged.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import sys
import threading
from pathlib import Path

from mcp import Client, MCPError, StdioServerParameters

from agent.apps import AppAccessDenied, AppNotFound
from agent.schemas import StatusArgs

ROOT = Path(__file__).resolve().parent.parent


def server_params(partner_id: str) -> StdioServerParameters:
    """How the host starts the server. The partner id is set here, and only here."""
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "agent.mcp_server"],
        # Only PARTNER_ID goes in here. The MCP library adds its own safe default (PATH, HOME and similar) and
        # nothing else, so OPENROUTER_API_KEY, which agent.model loads from .env into this process, never reaches
        # the server. An empty value still replaces any PARTNER_ID that was set in the parent.
        env={"PARTNER_ID": partner_id},
        cwd=str(ROOT),
    )


def _tool_text(result) -> str:
    return "\n".join(block.text for block in result.content if getattr(block, "text", None))


def _denied(text: str) -> str | None:
    """Return the "access denied: ..." sentence when the server refused another partner's app.

    The MCP library prefixes it with the tool name, so cut from the marker onward.
    """
    marker = "access denied:"
    start = text.find(marker)
    if start < 0:
        return None
    return text[start:].strip()


def _not_found(text: str) -> str | None:
    """Return the shared sentence when the server reported a missing app.

    The MCP library prefixes that sentence with the tool name. Both the unknown app
    and another partner's app get the same prefix, and this keeps `app <id> not found`.
    """
    marker = "app "
    start = text.rfind(marker)
    if start < 0:
        return None
    sentence = text[start:].strip()
    if sentence.endswith(" not found"):
        return sentence
    return None


class AppStatusClient:
    """One server process for one question. Retries reuse it."""

    def __init__(self, partner_id: str, tool_timeout_s: float = 10):
        self.partner_id = partner_id
        # The loop's thread timeout is the backstop. This one finishes first, so a retry starts clean.
        self._read_timeout = max(1.0, tool_timeout_s - 1)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._queue: asyncio.Queue | None = None
        self._started = threading.Event()
        self._startup_error: BaseException | None = None

    def start(self) -> None:
        """Open the child process. Call close when the question is finished."""
        self._startup_error = None
        self._started.clear()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="mcp-app-status", daemon=True)
        self._thread.start()
        if not self._started.wait(timeout=15):
            self.close()
            raise RuntimeError("MCP client did not start")
        if self._startup_error is not None:
            error = self._startup_error
            self.close()
            raise error

    def _run(self) -> None:
        loop = self._loop
        assert loop is not None
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._session())
        except Exception as exc:
            self._startup_error = exc
        finally:
            if not loop.is_closed():
                loop.close()
            self._started.set()

    async def _session(self) -> None:
        self._queue = asyncio.Queue()
        async with Client(server_params(self.partner_id)) as client:
            self._started.set()
            while True:
                job = await self._queue.get()
                if job is None:
                    return
                app_id, future = job
                try:
                    result = await client.call_tool(
                        "get_app_status",
                        {"app_id": app_id},
                        read_timeout_seconds=self._read_timeout,
                    )
                except MCPError as exc:
                    # The stdio client reports a slow server as MCPError. The retry list understands TimeoutError.
                    if "timed out" in str(exc).lower():
                        future.set_exception(TimeoutError(str(exc)))
                    else:
                        future.set_exception(exc)
                except Exception as exc:
                    future.set_exception(exc)
                else:
                    future.set_result(result)

    def get_app_status(self, args: StatusArgs) -> dict:
        """Call the server with the app id only. A not-found result raises AppNotFound once."""
        if self._loop is None or self._queue is None or not self._loop.is_running():
            raise RuntimeError("MCP client is not started")
        # A plain future. This method is synchronous, so it does not use the asyncio loop it is calling.
        future = concurrent.futures.Future()
        self._loop.call_soon_threadsafe(self._queue.put_nowait, (args.app_id, future))
        result = future.result(timeout=self._read_timeout + 0.5)
        text = _tool_text(result)
        if result.is_error:
            denied = _denied(text)
            if denied is not None:
                raise AppAccessDenied(denied)
            sentence = _not_found(text)
            if sentence is not None:
                raise AppNotFound(sentence)
            raise RuntimeError(text)
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise RuntimeError("app status result was not an object")
        return payload

    def close(self) -> None:
        """Stop the child. Safe to call when start failed partway through."""
        loop = self._loop
        thread = self._thread
        queue = self._queue
        try:
            if loop is not None and queue is not None and loop.is_running():
                loop.call_soon_threadsafe(queue.put_nowait, None)
        except RuntimeError:
            # The loop stopped while we were asking it to shut down.
            pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        self._loop = None
        self._thread = None
        self._queue = None

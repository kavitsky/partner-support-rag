"""GET /demo: a one-page browser UI for live demos (api/static/demo.html).

The page is static: no API key is needed to load it, because it holds no data. It asks for the key, keeps it in memory
only, and calls the normal /v1 endpoints from the same origin, so no CORS setup is needed.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter()

PAGE = (Path(__file__).resolve().parent / "static" / "demo.html").read_text(encoding="utf-8")

# The browser enforces this: the page may load and call only its own origin (no CDN, no tracker, no exfiltration by a
# script). 'unsafe-inline' is needed because the CSS and JS live inside the one HTML file.
CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


@router.get("/demo", include_in_schema=False)
async def demo_page() -> HTMLResponse:
    return HTMLResponse(PAGE, headers={"Content-Security-Policy": CSP, "Cache-Control": "no-store"})

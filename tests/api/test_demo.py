"""GET /demo: the static demo page. It must load without a key and must never turn API text into HTML."""

from __future__ import annotations

import re


async def test_demo_page_is_served_without_a_key_and_is_safe(aclient):
    r = await aclient.get("/demo")  # no X-API-Key: the page holds no data, it asks for the key itself
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "connect-src 'self'" in r.headers["content-security-policy"]  # the browser blocks calls to other hosts
    html = r.text
    assert "Partner Support RAG" in html
    # Model output is untrusted: the page writes text with textContent only, so innerHTML must not appear at all.
    assert "innerHTML" not in html
    assert "outerHTML" not in html and "insertAdjacentHTML" not in html and "document.write" not in html
    # Offline and same-origin only: no absolute URL to any host (no CDN, fonts, analytics).
    assert re.findall(r"https?://", html) == []
    # The key stays in memory: no browser storage.
    assert "localStorage" not in html and "sessionStorage" not in html


async def test_demo_does_not_appear_in_the_api_schema(aclient):
    r = await aclient.get("/openapi.json")
    assert "/demo" not in r.json()["paths"]

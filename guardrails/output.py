"""Output guard: what leaves the system is checked by code, whatever the model was told.

1. Format. The RAG answer is a strict JSON object and rag/answer.py `_validate` already rejects unknown source ids,
   claims without a source and an "answered" status with no claims. The agent's text has no schema, so it gets rules 2-3.
2. Egress. An email address or a URL in the reply must already appear in the sources the model was given (or in the
   documentation URLs). A successful injection that says "send the report to attacker@evil.example" can make the model
   WRITE that address; it cannot make it reach the user, because this filter removes it and records the block.
3. Secrets. Anything shaped like a key or token is removed (guardrails/pii.py SECRET rule).

Why egress and not just "tell the model not to": a prompt is a request. This function is the control.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from guardrails import pii

_URL = re.compile(r"https?://[^\s)\]>\"']+")
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
REMOVED = "[removed by output guard]"


@dataclass
class OutputVerdict:
    text: str
    blocked: list[str] = field(default_factory=list)  # reasons: "email", "url", "secret"

    @property
    def changed(self) -> bool:
        return bool(self.blocked)


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def check(text: str, allowed_context: str, allowed_urls: list[str] | None = None) -> OutputVerdict:
    """Return the text with disallowed emails, URLs and secrets removed.

    `allowed_context` is the text the model saw (sources, tool results, the masked question). A value that appears
    there is allowed: it is documentation, not something the model invented or was told to send.
    `allowed_urls` are the documentation URLs of the sources; their host is allowed too.
    """
    blocked: list[str] = []
    ctx = allowed_context.lower()
    hosts = {_host(u) for u in (allowed_urls or []) if u}

    def drop_url(m: re.Match) -> str:
        url = m.group().rstrip(".,;")
        if url.lower() in ctx or _host(url) in hosts:
            return m.group()
        blocked.append("url")
        return REMOVED

    def drop_email(m: re.Match) -> str:
        if m.group().lower() in ctx:
            return m.group()
        blocked.append("email")
        return REMOVED

    out = _URL.sub(drop_url, text)
    out = _EMAIL.sub(drop_email, out)
    masked = pii.mask(out)
    if masked.found.get("SECRET"):
        blocked.append("secret")
        # Only the secrets are replaced: phones and tax numbers in a reply are the documentation's business.
        out = re.sub(r"\bsk-[A-Za-z0-9_\-]{16,}|\bBearer\s+[A-Za-z0-9._\-]{16,}|\bAKIA[0-9A-Z]{16}\b", REMOVED, out)
    return OutputVerdict(out, blocked)

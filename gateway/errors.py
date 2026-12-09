"""Provider failures, classified once so retry, failover, metrics and the API all speak about the same four kinds."""

from __future__ import annotations

import openai

from agent.model import ModelRejected, ModelUnavailable

# The kinds are metric labels too (provider_errors_total{kind=...}), so keep the set small and fixed.
KINDS = ("timeout", "rate_limited", "server_error", "connection", "circuit_open")  # circuit_open: skipped without a call


class ProviderUnavailable(ModelUnavailable):
    """The provider timed out, refused a connection, rate-limited us (429) or failed on its side (5xx).

    Retrying later, or on another model, can help. `kind` is one of KINDS.
    """

    def __init__(self, kind: str, message: str = ""):
        super().__init__(message or kind)
        self.kind = kind


def classify(e: Exception) -> Exception:
    """Map an SDK exception to ProviderUnavailable (transient) or ModelRejected (retrying cannot help).

    The message holds the error type and status code only, never the response body: a body can echo the prompt.
    """
    if isinstance(e, openai.APITimeoutError):
        return ProviderUnavailable("timeout", "APITimeoutError")
    if isinstance(e, openai.RateLimitError):
        return ProviderUnavailable("rate_limited", "RateLimitError (HTTP 429)")
    if isinstance(e, openai.InternalServerError):
        return ProviderUnavailable("server_error", f"InternalServerError (HTTP {getattr(e, 'status_code', 5)})")
    if isinstance(e, openai.APIConnectionError):
        return ProviderUnavailable("connection", "APIConnectionError")
    status = getattr(e, "status_code", None)
    return ModelRejected(type(e).__name__ + (f" (HTTP {status})" if status else ""))


__all__ = ["KINDS", "ModelRejected", "ModelUnavailable", "ProviderUnavailable", "classify"]

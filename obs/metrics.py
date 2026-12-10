"""Prometheus metrics, grouped by the four golden signals. Scraped from GET /metrics.

LATENCY    api_request_seconds, api_ttft_seconds, pipeline_stage_seconds
TRAFFIC    api_requests_total, answers_total, cache_total, llm_tokens_total, llm_cost_usd_total
ERRORS     api_requests_total{status=5xx}, provider_errors_total{kind=429/5xx/timeout/connection},
           dependency_errors_total{dependency=redis}, guardrail_blocks_total,
           answers_total{status=not_in_docs} (the "I don't know" share)
SATURATION rate_limited_total (limits hit), jobs_running (queue), budget_used_ratio, in_flight_requests

Label values are small fixed sets (endpoint names, status classes, error kinds, API key ids). Never a user's text or id:
unbounded labels would blow up the metrics store, and free text could carry PII into the monitoring system.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

_LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 13, 20, 40, 60, 90)

REQUESTS = Counter("api_requests_total", "HTTP requests", ["endpoint", "status"])
LATENCY = Histogram("api_request_seconds", "End-to-end request time", ["endpoint"], buckets=_LATENCY_BUCKETS)
TTFT = Histogram("api_ttft_seconds", "Time to the first streamed token", ["endpoint"], buckets=_LATENCY_BUCKETS)
STAGE = Histogram("pipeline_stage_seconds", "Time per pipeline stage", ["stage"], buckets=_LATENCY_BUCKETS)

ANSWERS = Counter("answers_total", "Answers by outcome (answered, not_in_docs, degraded, blocked)", ["endpoint", "status"])
CACHE = Counter("cache_total", "Cache lookups", ["result"])  # hit, miss, wait_hit, bypass
TOKENS = Counter("llm_tokens_total", "Model tokens", ["model", "direction"])
COST = Counter("llm_cost_usd_total", "Model spend in USD", ["model"])

PROVIDER_CALLS = Counter("provider_calls_total", "Model provider calls", ["model", "outcome"])  # ok or an error kind
PROVIDER_ERRORS = Counter("provider_errors_total", "Model provider errors", ["model", "kind"])
FAILOVER = Counter("failover_total", "Calls moved to another model or degraded", ["from_model", "to", "reason"])
BREAKER_OPEN = Gauge("provider_breaker_open", "1 while the circuit breaker for a model is open", ["model"])
# Our own infrastructure failing (not the model provider). Rate limit, budget, cache, jobs and approvals all live in Redis.
DEPENDENCY_ERRORS = Counter("dependency_errors_total", "Requests that failed because a dependency was down", ["dependency"])

GUARD_BLOCKS = Counter("guardrail_blocks_total", "Guardrail interventions", ["guard", "reason"])
PII_MASKED = Counter("pii_masked_total", "Values masked before the model", ["label"])

RATE_LIMITED = Counter("rate_limited_total", "Requests refused by a limit", ["kind"])  # requests, budget
IN_FLIGHT = Gauge("in_flight_requests", "Requests being served right now")
JOBS_RUNNING = Gauge("jobs_running", "Background jobs running")
JOBS = Counter("jobs_total", "Background jobs by final status", ["status"])
BUDGET_USED = Gauge("budget_used_ratio", "Share of the daily budget spent", ["key"])


def status_class(code: int) -> str:
    return f"{code // 100}xx"

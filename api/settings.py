"""Settings: numbers from config.toml [api], secrets and addresses from the environment (.env), never from code."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field


def hash_key(secret: str) -> str:
    """sha256 of an API key. Only hashes are kept in memory and in Redis; the key itself is never stored or logged."""
    return hashlib.sha256(secret.encode()).hexdigest()


def parse_api_keys(raw: str) -> dict[str, str]:
    """'demo:secret1,partner-a:secret2' -> {sha256(secret): key_id}. The id is what logs, metrics and Redis show."""
    out: dict[str, str] = {}
    for item in filter(None, (p.strip() for p in raw.split(","))):
        key_id, sep, secret = item.partition(":")
        if not sep or not key_id or not secret:
            raise ValueError("API_KEYS must look like 'id:secret,id2:secret2'")
        out[hash_key(secret)] = key_id
    return out


@dataclass(frozen=True)
class Settings:
    redis_url: str
    api_keys: dict[str, str] = field(repr=False)  # hash -> key id; repr=False keeps hashes out of tracebacks
    rate_limit_per_minute: int
    rate_limit_window_s: int
    daily_budget_usd: float
    reserve_usd_answer: float
    reserve_usd_agent: float
    cache_ttl_s: int
    single_flight_wait_s: float
    job_ttl_s: int
    job_concurrency: int
    batch_max_questions: int
    request_timeout_s: float
    trace_log: str
    index_fixtures: bool
    partner_id: str
    autonomy: str = "read_only"  # side effects over HTTP are never run by the model's say-so (see api/approvals.py)


def load_settings(cfg: dict, env: dict | None = None) -> Settings:
    env = os.environ if env is None else env
    a = cfg["api"]
    return Settings(
        redis_url=env.get("REDIS_URL", "redis://localhost:6379/0"),
        api_keys=parse_api_keys(env.get("API_KEYS", "")),
        rate_limit_per_minute=int(env.get("RATE_LIMIT_PER_MINUTE") or a["rate_limit_per_minute"]),  # env wins: a benchmark run raises it
        rate_limit_window_s=int(a["rate_limit_window_s"]),
        daily_budget_usd=float(a["daily_budget_usd"]),
        reserve_usd_answer=float(a["reserve_usd_answer"]),
        reserve_usd_agent=float(a["reserve_usd_agent"]),
        cache_ttl_s=int(a["cache_ttl_s"]),
        single_flight_wait_s=float(a["single_flight_wait_s"]),
        job_ttl_s=int(a["job_ttl_s"]),
        job_concurrency=int(a["job_concurrency"]),
        batch_max_questions=int(a["batch_max_questions"]),
        request_timeout_s=float(a["request_timeout_s"]),
        trace_log=str(a["trace_log"]),
        index_fixtures=bool(a["index_fixtures"]),
        partner_id=env.get("PARTNER_ID", "").strip(),
    )

"""Failure drill: send steady traffic for a few minutes while the provider is broken, to watch the alert go pending -> firing.

    FAULTS=provider_503_all RATE_LIMIT_PER_MINUTE=600 docker compose --profile monitoring up -d
    python -m bench.outage_drill --seconds 200
    open http://localhost:9090/alerts        # ProviderErrorRatioHigh: inactive -> pending -> FIRING
    docker compose up -d api                 # FAULTS unset again: the provider is "back"

Costs nothing: an injected fault raises before any request leaves the machine.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import time

import httpx

from bench.run import _key_from_env_file, load_questions


async def main(url: str, seconds: int, rps: float) -> None:
    key = _key_from_env_file()
    questions = itertools.cycle(load_questions())
    deadline = time.time() + seconds
    counts: dict[int, int] = {}
    async with httpx.AsyncClient(base_url=url, timeout=60) as client:
        while time.time() < deadline:
            q = next(questions) + f" (drill {time.time():.0f})"        # a new question each time: never a cache hit
            r = await client.post("/v1/answer", json={"question": q}, headers={"X-API-Key": key, "Cache-Control": "no-cache"})
            counts[r.status_code] = counts.get(r.status_code, 0) + 1
            await asyncio.sleep(1 / rps)
    print("status codes:", counts)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--seconds", type=int, default=200)
    ap.add_argument("--rps", type=float, default=1.0)
    a = ap.parse_args()
    asyncio.run(main(a.url, a.seconds, a.rps))

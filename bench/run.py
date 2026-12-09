"""Latency and cost benchmark against a running API (or an in-process fake with --dry).

What it measures, and how (each choice is a rubric item):
  * COLD: the very first request of the run, reported on its own. Restart the API first (make bench does) so it really
    is the first request of the process: ONNX models load, connections open, caches are empty.
  * WARM, UNCACHED: every question, several rounds, with `Cache-Control: no-cache`, so every number is a real pipeline run.
    A cache hit is a Redis lookup; mixing hits into the latency of the model path makes the p50 a fiction.
  * CACHED (answer only): the same questions again WITH the cache, reported as its own row (hit latency and hit ratio).
  * TTFT: for the agent, from the SSE stream (time until the first `token` event, measured by this client). /v1/answer
    returns one strict JSON object, so it is not streamed and its TTFT equals its end-to-end time (printed as n/a).
  * STAGES: the median of `stages_ms` the API returns, which comes from the same spans as the trace file.
  * COST per 1000 requests: mean of `usage.cost_usd` over uncached requests x 1000. The money comes from provider
    token counts times the price list in config.toml, not from a guess.
  * Distinct questions: the 28 questions of evals/testset.jsonl, each asked once per round.

    python -m bench.run --url http://localhost:8000 --label before --rounds 3
    python -m bench.run --dry                       # in-process fakes, no network, no money: checks the code path
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path

import httpx

from bench.stats import describe

ROOT = Path(__file__).resolve().parent.parent
NO_CACHE = {"Cache-Control": "no-cache"}


def load_questions(limit: int | None = None) -> list[str]:
    rows = [json.loads(line) for line in (ROOT / "evals" / "testset.jsonl").read_text().splitlines() if line.strip()]
    questions = list(dict.fromkeys(r["question"] for r in rows))  # distinct, order kept
    return questions[:limit] if limit else questions


async def call_answer(client: httpx.AsyncClient, question: str, headers: dict) -> dict:
    t0 = time.perf_counter()
    r = await client.post("/v1/answer", json={"question": question}, headers=headers, timeout=120)
    e2e = (time.perf_counter() - t0) * 1000
    out = {"status_code": r.status_code, "e2e_ms": round(e2e, 1), "ttft_ms": None}
    if r.status_code == 200:
        b = r.json()
        out.update(ok=True, cached=b["cached"], stages_ms=b["stages_ms"], cost_usd=b["usage"]["cost_usd"],
                   tokens_in=b["usage"]["input_tokens"], tokens_out=b["usage"]["output_tokens"], model=b["usage"]["model"],
                   outcome=b["status"], degraded=b["degraded"])
    else:
        out.update(ok=False, retry_after=r.headers.get("Retry-After"))
    return out


async def call_agent(client: httpx.AsyncClient, question: str, headers: dict) -> dict:
    """Stream /v1/agent/stream and time the first token as the client sees it."""
    t0 = time.perf_counter()
    ttft = None
    final = None
    async with client.stream("POST", "/v1/agent/stream", json={"question": question}, headers=headers, timeout=120) as r:
        if r.status_code != 200:
            await r.aread()
            return {"status_code": r.status_code, "ok": False, "e2e_ms": round((time.perf_counter() - t0) * 1000, 1), "ttft_ms": None, "retry_after": r.headers.get("Retry-After")}
        event = None
        async for line in r.aiter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                if event == "token" and ttft is None:
                    ttft = (time.perf_counter() - t0) * 1000
                elif event == "final":
                    final = json.loads(line[6:])
    e2e = (time.perf_counter() - t0) * 1000
    if not final:
        return {"status_code": 200, "ok": False, "e2e_ms": round(e2e, 1), "ttft_ms": ttft}
    return {"status_code": 200, "ok": True, "cached": False, "e2e_ms": round(e2e, 1), "ttft_ms": round(ttft, 1) if ttft else None,
            "stages_ms": final["stages_ms"], "cost_usd": final["usage"]["cost_usd"], "tokens_in": final["usage"]["input_tokens"],
            "tokens_out": final["usage"]["output_tokens"], "model": final["usage"]["model"], "outcome": final["stop"], "degraded": False}


CALLS = {"answer": call_answer, "agent": call_agent}


async def paced(client, fn, question, headers, max_per_minute: int | None):
    """Stay under the API's own rate limit; a 429 is retried after its Retry-After and not counted as a latency."""
    for _ in range(5):
        res = await fn(client, question, headers)
        if res["status_code"] != 429:
            return res
        await asyncio.sleep(min(float(res.get("retry_after") or 5), 65))
    return res


def summarize(samples: list[dict]) -> dict:
    ok = [s for s in samples if s.get("ok")]
    stage_names = sorted({k for s in ok for k in s["stages_ms"]})
    return {
        "requests": len(samples), "ok": len(ok),
        "e2e_ms": describe([s["e2e_ms"] for s in ok]),
        "ttft_ms": describe([s["ttft_ms"] for s in ok if s["ttft_ms"] is not None]),
        "stage_median_ms": {k: round(statistics.median([s["stages_ms"][k] for s in ok if k in s["stages_ms"]]), 1) for k in stage_names},
        "cost_per_1000_usd": round(statistics.fmean([s["cost_usd"] for s in ok]) * 1000, 4) if ok else None,
        "tokens_in_mean": round(statistics.fmean([s["tokens_in"] for s in ok]), 0) if ok else None,
        "tokens_out_mean": round(statistics.fmean([s["tokens_out"] for s in ok]), 0) if ok else None,
        "models": {m: sum(1 for s in ok if s["model"] == m) for m in sorted({s["model"] for s in ok if s.get("model")})},
        "outcomes": {o: sum(1 for s in ok if s["outcome"] == o) for o in sorted({s["outcome"] for s in ok})},
    }


async def bench_endpoint(client, endpoint: str, questions: list[str], rounds: int, key: str) -> dict:
    fn = CALLS[endpoint]
    headers = {"X-API-Key": key}
    uncached = {**headers, **NO_CACHE}
    result: dict = {}

    cold = await paced(client, fn, questions[0], uncached, None)               # the first request of the run, on its own
    result["cold"] = cold
    warm: list[dict] = []
    for _ in range(rounds):
        for q in questions:
            warm.append(await paced(client, fn, q, uncached, None))
    result["warm_uncached"] = summarize(warm)
    result["warm_samples"] = [{k: v for k, v in s.items() if k != "stages_ms"} | {"stages_ms": s.get("stages_ms")} for s in warm]

    if endpoint == "answer":                                                    # the agent endpoint has no cache
        for q in questions:
            await paced(client, fn, q, headers, None)                           # fill
        hits = [await paced(client, fn, q, headers, None) for q in questions]  # measure
        result["cached"] = summarize(hits)
        result["cached"]["hit_ratio"] = round(sum(1 for h in hits if h.get("cached")) / len(hits), 3)
    return result


def markdown(label: str, data: dict) -> str:
    lines = [f"### {label}", "", "| endpoint | run | n | e2e p50 | e2e p99 | TTFT p50 | $/1000 req | tokens in/out |", "|---|---|---|---|---|---|---|---|"]
    for ep, d in data["endpoints"].items():
        c = d["cold"]
        lines.append(f"| {ep} | cold (1st request) | 1 | {c.get('e2e_ms')} ms | - | {c.get('ttft_ms') or 'n/a'} | - | - |")
        w = d["warm_uncached"]
        lines.append(f"| {ep} | warm, uncached | {w['ok']}/{w['requests']} | {w['e2e_ms'].get('p50')} ms | {w['e2e_ms'].get('p99')} ms | {w['ttft_ms'].get('p50', 'n/a')} | {w['cost_per_1000_usd']} | {w['tokens_in_mean']:.0f} / {w['tokens_out_mean']:.0f} |")
        if "cached" in d:
            h = d["cached"]
            lines.append(f"| {ep} | cache hit | {h['ok']}/{h['requests']} | {h['e2e_ms'].get('p50')} ms | {h['e2e_ms'].get('p99')} ms | n/a | 0 | hit ratio {h['hit_ratio']} |")
    lines += ["", "Median ms per stage (warm, uncached):", ""]
    for ep, d in data["endpoints"].items():
        stages = ", ".join(f"{k} {v}" for k, v in d["warm_uncached"]["stage_median_ms"].items())
        lines.append(f"- {ep}: {stages}")
    return "\n".join(lines)


async def main_async(args) -> int:
    if args.dry:
        from bench.dry import dry_client

        context = dry_client()
    else:
        key = os.environ.get("BENCH_API_KEY") or _key_from_env_file()
        context = _live_client(args.url)
    async with context as (client, key):
        data = {"label": args.label, "url": "dry-run (fake model)" if args.dry else args.url, "rounds": args.rounds,
                "questions": len(load_questions(args.limit)), "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "endpoints": {}}
        for ep in args.endpoints:
            data["endpoints"][ep] = await bench_endpoint(client, ep, load_questions(args.limit), args.rounds, key)
    out = ROOT / "results" / "bench"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{args.label}.json").write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    print(markdown(args.label, data))
    return 0


def _key_from_env_file() -> str:
    """BENCH_API_KEY, or the secret of the first API_KEYS entry in .env. Read, used for the header, never printed."""
    raw = os.environ.get("API_KEYS", "")
    if not raw:
        env = ROOT / ".env"
        for line in env.read_text().splitlines() if env.exists() else []:
            if line.startswith("API_KEYS="):
                raw = line.split("=", 1)[1].strip()
    if not raw:
        raise SystemExit("Set BENCH_API_KEY, or API_KEYS in .env")
    return raw.split(",")[0].partition(":")[2]


class _live_client:
    def __init__(self, url: str):
        self.url = url

    async def __aenter__(self):
        self.client = httpx.AsyncClient(base_url=self.url)
        return self.client, os.environ.get("BENCH_API_KEY") or _key_from_env_file()

    async def __aexit__(self, *exc):
        await self.client.aclose()


def parse(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--label", default="run")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--limit", type=int, default=None, help="use only the first N questions (smoke test)")
    ap.add_argument("--endpoints", nargs="+", default=["answer", "agent"], choices=["answer", "agent"])
    ap.add_argument("--dry", action="store_true", help="in-process fake model: no network, no money")
    return ap.parse_args(argv)


if __name__ == "__main__":
    sys.exit(asyncio.run(main_async(parse())))

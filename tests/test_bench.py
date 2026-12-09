"""The benchmark's own code: percentiles, and one full dry run on fakes (so a broken benchmark is caught in CI, not at demo time)."""

from __future__ import annotations

import pytest

from bench.run import bench_endpoint, load_questions, markdown
from bench.stats import describe, percentile


def test_percentile_interpolates():
    xs = [10, 20, 30, 40]
    assert percentile(xs, 0) == 10 and percentile(xs, 100) == 40 and percentile(xs, 50) == 25
    assert percentile([5], 99) == 5 and percentile([], 50) is None


def test_describe_ignores_missing_values():
    d = describe([1.0, None, 3.0])
    assert d["n"] == 2 and d["p50"] == 2.0


def test_questions_are_distinct_and_enough():
    qs = load_questions()
    assert len(qs) == len(set(qs)) >= 20      # the case asks for at least 20 distinct queries


@pytest.mark.asyncio
async def test_dry_benchmark_end_to_end(monkeypatch):
    from bench.dry import dry_client

    async with dry_client() as (client, key):
        data = {"label": "t", "endpoints": {}}
        for ep in ("answer", "agent"):
            data["endpoints"][ep] = await bench_endpoint(client, ep, load_questions(5), rounds=2, key=key)
    answer, agent = data["endpoints"]["answer"], data["endpoints"]["agent"]
    assert answer["cold"]["ok"] and answer["warm_uncached"]["ok"] == 10      # 5 questions x 2 rounds
    assert answer["cached"]["hit_ratio"] == 1.0
    assert agent["warm_uncached"]["ttft_ms"]["n"] == 10                       # TTFT comes from the SSE stream
    assert answer["warm_uncached"]["cost_per_1000_usd"] > 0
    assert "model" in answer["warm_uncached"]["stage_median_ms"]
    assert "| answer | warm, uncached |" in markdown("t", data)

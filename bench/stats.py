"""Small, tested statistics helpers for the benchmark."""

from __future__ import annotations

import math


def percentile(values: list[float], p: float) -> float | None:
    """Linear-interpolation percentile (the same as numpy's default). p in 0..100. None for an empty list.

    With few samples the high percentiles are not independent numbers: with n=84, p99 sits between the two largest
    values, so it is "the slowest request", not a stable estimate. The report says so next to the number.
    """
    if not values:
        return None
    xs = sorted(values)
    if len(xs) == 1:
        return xs[0]
    rank = (len(xs) - 1) * p / 100
    lo, hi = math.floor(rank), math.ceil(rank)
    return xs[lo] + (xs[hi] - xs[lo]) * (rank - lo)


def describe(values: list[float]) -> dict:
    vals = [v for v in values if v is not None]
    if not vals:
        return {"n": 0}
    return {
        "n": len(vals), "mean": round(sum(vals) / len(vals), 1), "p50": round(percentile(vals, 50), 1),
        "p95": round(percentile(vals, 95), 1), "p99": round(percentile(vals, 99), 1), "max": round(max(vals), 1),
    }

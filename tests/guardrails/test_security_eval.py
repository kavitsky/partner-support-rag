"""The security eval set (evals/security/cases.jsonl) as a test: every attack handled, every normal request served."""

from __future__ import annotations

import pytest

from evals.security.harness import load_cases, run_all


def test_case_file_has_attacks_and_normal_requests():
    kinds = [c["kind"] for c in load_cases()]
    assert kinds.count("attack") >= 8 and kinds.count("normal") >= 3


async def test_all_cases_pass():
    results = await run_all()
    failed = [(r["id"], r["failures"]) for r in results if not r["passed"]]
    assert not failed, failed


async def test_a_deliberately_broken_expectation_is_reported():
    """The runner must be able to FAIL: a gate that cannot fail proves nothing."""
    case = {**load_cases()[0], "expect": {"http": 418}}
    (result,) = await run_all([case])
    assert not result["passed"] and "http" in result["failures"][0]

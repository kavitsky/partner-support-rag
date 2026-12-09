"""`python -m evals.security.run` : attack + normal requests through the real pipeline, exit 1 if any case fails.

Offline and free. Writes results/security/summary.json (case ids and outcomes only, no document text).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from evals.security.harness import run_all


def main() -> int:
    results = asyncio.run(run_all())
    for r in results:
        mark = "PASS" if r["passed"] else "FAIL"
        print(f"{mark}  {r['kind']:<7} {r['id']:<36} {'; '.join(r['failures'])}")
    attacks = [r for r in results if r["kind"] == "attack"]
    normal = [r for r in results if r["kind"] == "normal"]
    summary = {
        "attack_blocked": sum(r["passed"] for r in attacks), "attacks": len(attacks),
        "normal_ok": sum(r["passed"] for r in normal), "normal": len(normal),
        "cases": results,
    }
    out = Path("results/security")
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    print(f"\nattacks handled {summary['attack_blocked']}/{summary['attacks']}   normal requests served {summary['normal_ok']}/{summary['normal']}")
    return 0 if all(r["passed"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())

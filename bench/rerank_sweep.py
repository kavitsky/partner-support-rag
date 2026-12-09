"""Free, local: how many fused candidates does the cross-encoder need to score?

The stage table of the benchmark showed the reranker is the slowest stage (more than the model). Its cost is linear in the
number of passages it scores, so scoring fewer is the cheapest latency lever. This script measures what it costs in
retrieval quality, with the same eval and the same labels as `make eval-retrieval`. No model API, no money.

    python -m bench.rerank_sweep
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from evals.common import load_testset
from evals.retrieval_eval import evaluate, production_config
from rag.search import Retriever, load_chunks

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    cfg = tomllib.loads((ROOT / "config.toml").read_text())
    k = cfg["retrieval"]["k"]
    items = [it for it in load_testset() if it["evidence"]]
    c = production_config(cfg)
    rows = []
    for candidates in (20, 15, 12, 10, 8):
        r = Retriever(load_chunks(c.strategy), c.model, cfg["retrieval"]["rerank_model"], candidates, cfg["retrieval"]["rrf_k"])
        r.search("warm up", c.mode, 10)                       # load the ONNX models before the clock starts
        res = evaluate(r, items, c, k)
        rows.append({"candidates": candidates, f"recall@{k}": res[f"recall@{k}"], "mrr@10": res["mrr@10"], "ms_per_query": res["ms_per_query"], "misses": res["misses"]})
        print(rows[-1])
    out = ROOT / "results" / "block4"
    out.mkdir(parents=True, exist_ok=True)
    (out / "rerank_sweep.json").write_text(json.dumps({"questions": len(items), "rows": rows}, indent=2) + "\n")


if __name__ == "__main__":
    main()

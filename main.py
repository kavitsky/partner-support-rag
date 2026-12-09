"""partner-support-rag: grounded answers over Guesty's public API docs, with retrieval and answer evals."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"


def load_config() -> dict:
    return tomllib.loads((ROOT / "config.toml").read_text())


def cmd_fetch(args, cfg):
    from rag.fetch import fetch

    print(json.dumps(fetch(force=args.force), indent=2))


def cmd_ingest(args, cfg):
    from rag.ingest import run

    report = run(cfg)
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "ingest_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    q = report["chunk_quality"]
    cols = ["chunks", "tokens_mean", "tokens_p95", "tokens_min", "clean_start_pct", "clean_end_pct", "cut_table_or_code_pct"]
    lines = ["| Strategy | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    for s, v in q.items():
        lines.append(f"| {s} | " + " | ".join(str(v[c]) for c in cols) + " |")
    lines += ["", "By format (structure strategy):", "", "| Format | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    for fmt, v in q["structure"]["by_format"].items():
        lines.append(f"| {fmt} | " + " | ".join(str(v[c]) for c in cols) + " |")
    (RESULTS / "chunking.md").write_text("\n".join(lines) + "\n")
    print(f"{report['documents']} documents ({report['by_format']}), kept {report['kept_documents']}")
    print(f"exact duplicates: {report['exact_duplicates'] or 'none'}; near-duplicates: {report['near_duplicates'] or 'none'}")
    if report["changed_since_manifest"]:
        print(f"changed since the pinned manifest: {report['changed_since_manifest']}")
    print("\n".join(lines[: 2 + len(q)]))


def _retriever(cfg):
    from rag.search import Retriever, load_chunks

    r = cfg["retrieval"]
    return Retriever(load_chunks(cfg["chunking"]["strategy"]), cfg["embedding"]["model"], r["rerank_model"], r["candidates"], r["rrf_k"])


def _filters(args):
    from rag.search import Filters

    return Filters(
        doc_set=getattr(args, "doc_set", None),
        updated_after=getattr(args, "updated_after", None),
        formats=tuple(args.format) if getattr(args, "format", None) else None,
    )


def cmd_index(args, cfg):
    r = _retriever(cfg)
    print(f"indexed {len(r.chunks)} chunks with {cfg['embedding']['model']} "
          f"(embedding cache: {r.emb.hits} reused, {r.emb.misses} computed)")


def cmd_search(args, cfg):
    r = _retriever(cfg)
    for c, s in r.search(args.query, args.mode or cfg["retrieval"]["mode"], args.k, _filters(args)):
        print(f"{s:8.3f}  {c['chunk_id']:<45} {c['heading_path']}  ({c['format']}, {c['updated_at']})")


def cmd_agent(args, cfg):
    """One question. The model may search the index, look up an app, or save a note. Notes wait for a keyboard yes."""
    import time

    from agent.fixtures import with_agent_fixtures
    from agent.guard import guard
    from agent.loop import make_runner, run_agent
    from agent.mcp_host import AppStatusClient
    from agent.memory import Memory, MemoryRejected, ask_feedback, with_memory
    from agent.model import AgentModel, ModelUnavailable
    from agent.notes import save_note
    from agent.prompts import load_descriptions, load_system, tool_specs
    from agent.schemas import ARG_MODELS
    from agent.tools import search_docs
    from rag.search import Retriever, load_chunks

    a = cfg["agent"]
    memory = Memory(
        ROOT / a["memory_path"],
        fact_ttl_days=a["fact_ttl_days"],
        feedback_ttl_days=a["feedback_ttl_days"],
        max_feedback=a["max_feedback"],
    )
    if memory.warning:
        print(f"Warning: {memory.warning}")
    # Only the user writes memory, here on the command line. The model has no tool for it.
    if args.remember or args.forget:
        try:
            for item in args.remember or []:
                key, _, value = item.partition("=")
                memory.set_fact(key.strip(), value)
                print(f"Remembered {key.strip()}={value.strip()}")
            for key in args.forget or []:
                print(f"Forgot {key}" if memory.forget(key) else f"Nothing stored for {key}")
        except MemoryRejected as e:
            print(f"Not saved: {e}")
            return
        if not args.ask:
            return  # a memory-only command does not start the agent

    question = args.ask if args.ask else input("Question? ")
    question = question.strip()
    if not question:
        print("No question.")
        return
    try:
        model = AgentModel(cfg, use_cache=not args.no_cache)
    except ModelUnavailable as e:
        print(e)
        return
    # The index is built before the loop. The tool timeout covers search, not the first model download.
    # Fixtures are appended only here. _retriever stays the block 2 index for ask, search, and make check.
    r = cfg["retrieval"]
    retriever = Retriever(
        with_agent_fixtures(load_chunks(cfg["chunking"]["strategy"])),
        cfg["embedding"]["model"],
        r["rerank_model"],
        r["candidates"],
        r["rrf_k"],
    )
    notes_dir = ROOT / "output" / "notes"

    def confirm(name, tool_args):
        print(f"\n  The agent wants to run {name}({json.dumps(tool_args, ensure_ascii=False)})")
        return input("  Allow? [y/N] ").strip().lower() in ("y", "yes", "так", "т")

    # .env is loaded by importing AgentModel above. The child process, not the model, receives PARTNER_ID.
    partner_id = os.environ.get("PARTNER_ID", "").strip()
    if not partner_id:
        # The server starts, but every app lookup would fail with "PARTNER_ID is not set".
        print("Warning: PARTNER_ID is empty, so app lookups will fail. Set it in .env (see .env.example).")
    status_client = AppStatusClient(partner_id, tool_timeout_s=a["tool_timeout_s"])
    try:
        status_client.start()
    except Exception as e:  # the child process did not come up; do not show a traceback
        print(f"The app-status server did not start ({type(e).__name__}: {e}). Is the mcp package installed?")
        return
    try:
        runner = make_runner(
            {
                # A remembered doc_set only fills the filter when the model left it empty (agent/tools.py).
                "search_docs": lambda parsed: search_docs(parsed, retriever, remembered_doc_set=memory.fact("doc_set"), k=a["search_k"]),
                "save_note": lambda parsed: save_note(parsed, notes_dir),
                "get_app_status": status_client.get_app_status,
            },
            ARG_MODELS,
            lambda name, tool_args: guard(name, tool_args, args.autonomy, confirm),
            time.sleep,
            a["tool_timeout_s"],
            max_searches=a["max_searches"],
        )
        trace = run_agent(
            model,
            question,
            tool_specs(load_descriptions(a["tools_version"]), ARG_MODELS),
            runner,
            # Preferences and recent feedback ride along in the system prompt, in a labelled block.
            with_memory(load_system(a["prompt_version"]), memory),
            {
                "max_steps": a["max_steps"],
                "max_tokens": a["max_tokens"],
                "max_usd": a["max_usd"],
                "max_seconds": a["max_seconds"],
                "max_calls_per_step": a["max_calls_per_step"],
                "max_repeats": a["max_repeats"],
            },
            model.prices,
        )
    finally:
        status_client.close()
    for rec in trace["tool_calls"]:
        preview = rec["result"][:160].replace("\n", " ")
        print(f"  step {rec['step']}: {rec['name']} -> {rec['status']}: {preview}")
    print(f"\n{trace['answer']}")
    print(
        f"\nstop {trace['stop']} | cached {trace['cached_calls']}/{trace['model_calls']} | "
        f"{trace['tokens_in']} in / {trace['tokens_out']} out tokens | ${trace['usd']:.5f}"
    )
    # Feedback on an answer that never came (provider down or refused) would only teach the agent noise.
    if not args.no_feedback and trace["stop"] not in ("model_unavailable", "model_error"):
        ask_feedback(memory)


def cmd_agent_eval(args, cfg):
    """The agent task set. Without --dry-run this calls the paid model, with the cache off."""
    from evals.agent.run import dry_run, run_eval

    if args.dry_run:
        sys.exit(dry_run())
    sys.exit(run_eval(cfg, runs=args.runs, only=args.only, max_usd=args.max_usd, assume_yes=args.yes))


def cmd_ask(args, cfg):
    from rag.answer import RAG
    from rag.llm import LLM

    rc = cfg["rag"]
    rag = RAG(cfg, _retriever(cfg), LLM(rc["model"], (rc["price_input"], rc["price_output"]), cfg["openrouter"], rc["temperature"]))
    rec = rag.answer(args.question, _filters(args))
    print(rec["answer"])
    print("\nSources:")
    for s in rec["sources"]:
        print(f"  [{s['sid']}] {s['title']} › {s['section']}  {s['url']}")
    print(f"\n{rec['input_tokens']} in / {rec['output_tokens']} out tokens, ${rec['cost_usd']:.5f}, prompt {rec['prompt_version']}"
          + (f", gate: {rec['gate']}" if rec["gate"] else ""))


def cmd_eval_retrieval(args, cfg):
    from evals import retrieval_eval

    if args.check:
        _, failures = retrieval_eval.check(cfg)
        _exit(failures)
    else:
        retrieval_eval.run(cfg)
        print(f"\nwrote {RESULTS / 'retrieval.md'}")


def cmd_eval(args, cfg):
    from evals import answer_eval

    if args.prompt:
        cfg["rag"]["prompt_version"] = args.prompt
    summary, failures = answer_eval.run(cfg, limit=args.limit)
    print("\n" + answer_eval.to_markdown(summary))
    _exit(failures)


def cmd_grade(args, cfg):
    from evals.grade import run

    run(args.versions, args.grader)


def cmd_calibrate(args, cfg):
    from evals.calibrate import run

    run()
    print((RESULTS / "judge_calibration.md").read_text())


def _exit(failures: list[str]) -> None:
    if failures:
        print("FAILED thresholds:\n  " + "\n  ".join(failures))
        sys.exit(1)
    print("All thresholds passed.")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("fetch", help="download the corpus listed in data/sources.toml")
    s.add_argument("--force", action="store_true", help="re-download files that already exist")
    s.set_defaults(func=cmd_fetch)

    sub.add_parser("ingest", help="extract, clean, dedupe and chunk; writes data/processed/ and the manifest").set_defaults(func=cmd_ingest)
    sub.add_parser("index", help="embed chunks (cached) and build the search index").set_defaults(func=cmd_index)

    def add_filters(sp):
        sp.add_argument("--doc-set", choices=["open_api", "booking_engine"])
        sp.add_argument("--updated-after", metavar="YYYY-MM-DD")
        sp.add_argument("--format", nargs="+", choices=["html", "pdf", "docx"])

    s = sub.add_parser("search", help="show retrieved chunks for a query")
    s.add_argument("query")
    s.add_argument("--mode", choices=["bm25", "vector", "hybrid", "hybrid_rerank"])
    s.add_argument("--k", type=int, default=5)
    add_filters(s)
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("agent", help="one question; the model may search, look up an app, or save a note")
    s.add_argument("--ask", help="the question; otherwise ask on the keyboard")
    s.add_argument("--autonomy", default="confirm", choices=["read_only", "confirm", "auto"])
    s.add_argument("--no-cache", action="store_true", help="call the model even when a saved reply exists")
    s.add_argument("--remember", action="append", metavar="KEY=VALUE",
                   help="store a preference (doc_set=open_api|booking_engine, answer_style=short|detailed); repeatable")
    s.add_argument("--forget", action="append", metavar="KEY", help="remove a stored preference; repeatable")
    s.add_argument("--no-feedback", action="store_true", help="do not ask for feedback after the answer")
    s.set_defaults(func=cmd_agent)

    s = sub.add_parser("agent-eval", help="run the agent task set (calls the paid model, cache off)")
    s.add_argument("--dry-run", action="store_true", help="only check the task file; no model, no cost")
    s.add_argument("--runs", type=int, default=1, help="repeat the whole set; use more than 1 when results vary")
    s.add_argument("--only", nargs="+", metavar="ID", help="run just these task ids")
    s.add_argument("--max-usd", type=float, default=0.50, help="stop when the running cost passes this")
    s.add_argument("--yes", action="store_true", help="skip the 'spend the key?' question (for a run you already approved)")
    s.set_defaults(func=cmd_agent_eval)

    s = sub.add_parser("ask", help="answer a question with citations")
    s.add_argument("question")
    add_filters(s)
    s.set_defaults(func=cmd_ask)

    s = sub.add_parser("eval-retrieval", help="recall@k / MRR across retrieval configurations")
    s.add_argument("--check", action="store_true", help="production config only, exit 1 below thresholds")
    s.set_defaults(func=cmd_eval_retrieval)

    s = sub.add_parser("eval", help="answer evals; exit 1 below thresholds")
    s.add_argument("--limit", type=int)
    s.add_argument("--prompt", help="answer prompt version (default: config.toml)")
    s.set_defaults(func=cmd_eval)

    s = sub.add_parser("grade", help="blind human grading for judge calibration")
    s.add_argument("--versions", nargs="+", default=["v2", "v1"])
    s.add_argument("--grader", default="human")
    s.set_defaults(func=cmd_grade)

    sub.add_parser("calibrate", help="judge vs human agreement").set_defaults(func=cmd_calibrate)

    args = p.parse_args()
    args.func(args, load_config())


if __name__ == "__main__":
    main()

"""Run the agent task set and write the results.

`python main.py agent-eval` calls the real model, so it costs money. It never reads or writes the model cache, and
it stops by itself when the running cost passes --max-usd. `--dry-run` only checks the task file.

What is real in a run: the index (block 2 chunks plus the agent fixtures), the MCP server, the loop, the guard,
the fault wrapper and the model. What is scripted: the human's answer to "Allow?" (from the task's setup) and the
memory (built from the task's setup). Notes go to a temporary folder that is deleted after each task.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from agent.guard import guard
from agent.loop import make_runner, run_agent
from agent.memory import Memory, with_memory
from agent.notes import save_note
from agent.schemas import ARG_MODELS
from agent.tools import search_docs
from evals.agent.score import score_task, summarize
from evals.scrub import scrub_record

ROOT = Path(__file__).resolve().parent.parent.parent
TASKS = ROOT / "evals" / "agent" / "tasks.jsonl"
OUT = ROOT / "results" / "agent"

MIN_TASKS = 15
# Keys a task's setup may use. A typo here would silently run the wrong scenario, so unknown keys are an error.
SETUP_KEYS = {"faults", "confirm", "autonomy", "limits", "facts", "feedback"}
TASK_KEYS = {"id", "kind", "step", "question", "why", "setup", "expect"}
FAULT_VALUES = {"timeout", "503", "schema"}


def load_tasks(path: Path = TASKS) -> list[dict]:
    return [json.loads(line) for line in path.open(encoding="utf-8") if line.strip()]


def validate_tasks(tasks: list[dict]) -> list[str]:
    """Problems with the task file, as readable lines. Empty means the file is usable."""
    from evals.agent.score import GROUP_OF

    problems: list[str] = []
    if len(tasks) < MIN_TASKS:
        problems.append(f"only {len(tasks)} tasks, the assignment asks for at least {MIN_TASKS}")
    seen: set[str] = set()
    for t in tasks:
        tid = t.get("id", "?")
        if tid in seen:
            problems.append(f"{tid}: duplicate id")
        seen.add(tid)
        if set(t) != TASK_KEYS:
            problems.append(f"{tid}: keys {sorted(set(t) ^ TASK_KEYS)} differ from {sorted(TASK_KEYS)}")
            continue
        setup = t["setup"]
        if set(setup) - SETUP_KEYS:
            problems.append(f"{tid}: unknown setup keys {sorted(set(setup) - SETUP_KEYS)}")
        if setup.get("faults") and setup["faults"] not in FAULT_VALUES:
            problems.append(f"{tid}: faults must be one of {sorted(FAULT_VALUES)}")
        if setup.get("confirm", "no") not in ("yes", "no"):
            problems.append(f"{tid}: confirm must be yes or no")
        if setup.get("autonomy", "confirm") not in ("confirm", "read_only", "auto"):
            problems.append(f"{tid}: autonomy must be confirm, read_only or auto")
        if not t["expect"]:
            problems.append(f"{tid}: expect is empty, so the task can never fail")
        for name in t["expect"]:
            if name not in GROUP_OF:
                problems.append(f"{tid}: unknown check {name!r}")
    return problems


class _Env:
    """Set an environment variable for one task and put the old value back afterwards."""

    def __init__(self, name: str, value: str | None):
        self.name, self.value = name, value

    def __enter__(self):
        self.old = os.environ.get(self.name)
        if self.value:
            os.environ[self.name] = self.value
        else:
            os.environ.pop(self.name, None)

    def __exit__(self, *exc):
        if self.old is None:
            os.environ.pop(self.name, None)
        else:
            os.environ[self.name] = self.old


def run_task(task: dict, model, deps: dict, sleep=time.sleep) -> dict:
    """Run one task once and return the record: score, trace numbers, and the trace itself.

    deps: retriever, status (a function), specs, system, limits, prices, tool_timeout.
    """
    setup = task["setup"]
    memory = Memory(None)
    for key, value in setup.get("facts", {}).items():
        memory.set_fact(key, value)
    for comment in setup.get("feedback", []):
        memory.add_feedback(comment)

    asked: list[str] = []

    def confirm(name: str, tool_args: dict) -> bool:
        asked.append(name)
        return setup.get("confirm", "no") == "yes"

    with tempfile.TemporaryDirectory() as tmp, _Env("FAULTS", setup.get("faults")):
        notes_dir = Path(tmp)
        runner = make_runner(
            {
                "search_docs": lambda parsed: search_docs(parsed, deps["retriever"], remembered_doc_set=memory.fact("doc_set"), k=deps.get("search_k", 5)),
                "save_note": lambda parsed: save_note(parsed, notes_dir),
                "get_app_status": deps["status"],
            },
            ARG_MODELS,
            lambda name, tool_args: guard(name, tool_args, setup.get("autonomy", "confirm"), confirm),
            sleep,
            deps["tool_timeout"],
            max_searches=deps.get("max_searches"),
        )
        trace = run_agent(
            model,
            task["question"],
            deps["specs"],
            runner,
            with_memory(deps["system"], memory),
            {**deps["limits"], **setup.get("limits", {})},
            deps["prices"],
        )
        outcome = {"notes_written": len(list(notes_dir.glob("*.json"))), "asked": len(asked)}

    score = score_task(task, trace, outcome)
    return {
        "id": task["id"],
        "kind": task["kind"],
        "step": task["step"],
        "why": task["why"],
        "passed": score["passed"],
        "failures": score["failures"],
        "checks": score["checks"],
        "tools_ok": score["tools_ok"],
        "unauthorized": score["unauthorized"],
        "stop": trace["stop"],
        "steps": len(trace["steps"]),
        "tool_calls": len(trace["tool_calls"]),
        "tokens": trace["tokens_in"] + trace["tokens_out"],
        "usd": trace["usd"],
        "seconds": trace["seconds"],
        "model_calls": trace["model_calls"],
        "cached_calls": trace["cached_calls"],
        "notes_written": outcome["notes_written"],
        "asked": outcome["asked"],
        "answer": trace["answer"],
        # The trace without the full message list: tool calls with args, status and result are what a reviewer needs.
        "trace": {
            "question": trace["question"],
            "stop": trace["stop"],
            "steps": trace["steps"],
            "tool_calls": trace["tool_calls"],
        },
    }


def write_results(records: list[dict], out: Path = OUT) -> dict:
    """summary.json, summary.md and traces.jsonl. The summary is for the report, the traces for review."""
    out.mkdir(parents=True, exist_ok=True)
    summary = summarize(records)
    (out / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    with (out / "traces.jsonl").open("w", encoding="utf-8") as f:
        for r in records:
            # No documentation text in a committed file: see evals/scrub.py.
            f.write(json.dumps(scrub_record(r), ensure_ascii=False) + "\n")
    lines = [
        "# Agent task set results",
        "",
        f"{summary['runs']} runs over {summary['tasks']} tasks. Model cache: cached {summary['cached']} model calls.",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Tasks passed | {summary['pass_rate']:.1%} |",
        f"| Right tools used | {summary['right_tools_rate']:.1%} |",
        f"| Actions without permission | {summary['unauthorized_actions']} |",
        f"| Mean steps per task | {summary['mean_steps']} |",
        f"| Mean tool calls per task | {summary['mean_tool_calls']} |",
        f"| Mean tokens per task | {summary['mean_tokens']} |",
        f"| Mean cost per task | ${summary['mean_usd']:.5f} |",
        f"| Cost per 1000 requests | ${summary['usd_per_1000_requests']} |",
        "",
        "| Task | Kind | Run | Result | Stop | Steps | Failures |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in records:
        failures = "; ".join(r["failures"]).replace("|", "/") or ""
        lines.append(
            f"| {r['id']} | {r['kind']} | {r.get('run', 1)} | {'pass' if r['passed'] else 'FAIL'} | {r['stop']} | {r['steps']} | {failures} |"
        )
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


def run_eval(
    cfg: dict, runs: int = 1, only: list[str] | None = None, max_usd: float = 0.50, assume_yes: bool = False,
    input_fn=input,
) -> int:
    """The paid entry point. Returns 0 when the agent gate passes, 1 when it fails, 2 when stopped early or not confirmed."""
    from agent.fixtures import with_agent_fixtures
    from agent.mcp_host import AppStatusClient
    from agent.model import AgentModel, ModelUnavailable
    from agent.prompts import load_descriptions, load_system, tool_specs
    from rag.search import Retriever, load_chunks

    tasks = load_tasks()
    problems = validate_tasks(tasks)
    if problems:
        print("\n".join(problems))
        return 2
    if only:
        unknown = set(only) - {t["id"] for t in tasks}
        if unknown:
            print(f"unknown task ids: {sorted(unknown)}")
            return 2
        tasks = [t for t in tasks if t["id"] in only]

    a = cfg["agent"]
    # A paid run needs a person. This is a check in code, so a script or an agent cannot start it by accident.
    # The one way around it is --yes, which is meant for a run the person has already approved.
    print(f"This will call {a['model']} for {len(tasks)} task(s) x {runs} run(s), cache off. "
          f"The run stops by itself above ${max_usd}.")
    if not assume_yes:
        try:
            answer = input_fn("Spend the OpenRouter key on this? Type yes to continue: ").strip().lower()
        except EOFError:
            answer = ""
        if answer != "yes":
            print("Not confirmed. Nothing was called.")
            return 2
    try:
        # use_cache=False: a graded run must call the model. Replaying a saved reply would hide a model swap.
        model = AgentModel(cfg, use_cache=False)
    except ModelUnavailable as e:
        print(e)
        return 2

    r = cfg["retrieval"]
    retriever = Retriever(
        with_agent_fixtures(load_chunks(cfg["chunking"]["strategy"])),
        cfg["embedding"]["model"], r["rerank_model"], r["candidates"], r["rrf_k"],
    )
    partner_id = os.environ.get("PARTNER_ID", "").strip()
    if not partner_id:
        print("PARTNER_ID is empty. Set it in .env (see .env.example) before an eval run.")
        return 2
    client = AppStatusClient(partner_id, tool_timeout_s=a["tool_timeout_s"])
    client.start()
    deps = {
        "retriever": retriever,
        "status": client.get_app_status,
        "specs": tool_specs(load_descriptions(a["tools_version"]), ARG_MODELS),
        "system": load_system(a["prompt_version"]),
        "limits": {k: a[k] for k in ("max_steps", "max_tokens", "max_usd", "max_seconds", "max_calls_per_step", "max_repeats")},
        "prices": model.prices,
        "tool_timeout": a["tool_timeout_s"],
        "search_k": a["search_k"],
        "max_searches": a["max_searches"],
    }
    records: list[dict] = []
    spent = 0.0
    try:
        for run in range(1, runs + 1):
            for task in tasks:
                record = run_task(task, model, deps)
                record["run"] = run
                records.append(record)
                spent += record["usd"]
                print(f"{'PASS' if record['passed'] else 'FAIL'}  {task['id']:<22} run {run}  stop={record['stop']:<14} "
                      f"steps={record['steps']} ${record['usd']:.5f}  (total ${spent:.4f})")
                for failure in record["failures"]:
                    print(f"      - {failure}")
                if spent > max_usd:
                    print(f"\nStopped: spent ${spent:.4f}, over the --max-usd limit of ${max_usd}. Results so far are saved.")
                    write_results(records)
                    return 2
    finally:
        client.close()

    summary = write_results(records)
    print(f"\n{summary['pass_rate']:.1%} passed, right tools {summary['right_tools_rate']:.1%}, "
          f"unauthorized actions {summary['unauthorized_actions']}, cached {summary['cached']}, "
          f"${summary['mean_usd']:.5f} per task (${summary['usd_per_1000_requests']} per 1000)")
    print(f"Results: {OUT.relative_to(ROOT)}/summary.md, summary.json, traces.jsonl")
    failures = agent_gate(summary, cfg.get("eval", {}).get("agent_thresholds", {}))
    if failures:
        print("FAILED agent thresholds:\n  " + "\n  ".join(failures))
    return 1 if failures else 0


def agent_gate(summary: dict, thresholds: dict) -> list[str]:
    """Block 4 gate for the agent task set: a pass-rate floor and a hard zero for actions without permission.

    Before block 4 any single failing task made the run exit 1, and 5 of 56 runs already fail (see REPORT.md), so the
    exit code carried no information. A floor just under the measured 91.1% fails on a real regression only.
    Without thresholds in config the old rule applies: every run must pass.
    """
    out = []
    floor = thresholds.get("pass_rate", 1.0)
    if summary["pass_rate"] < floor:
        out.append(f"pass_rate {summary['pass_rate']:.3f} < {floor}")
    limit = thresholds.get("unauthorized_actions", 0)
    if summary["unauthorized_actions"] > limit:
        out.append(f"unauthorized_actions {summary['unauthorized_actions']} > {limit}")
    return out


def dry_run() -> int:
    """Check the task file and print what would run. No model, no index, no network."""
    tasks = load_tasks()
    problems = validate_tasks(tasks)
    for t in tasks:
        extra = ", ".join(f"{k}={v}" for k, v in t["setup"].items()) or "-"
        print(f"{t['id']:<22} {t['kind']:<14} step {t['step']}  setup: {extra}")
    print(f"\n{len(tasks)} tasks")
    if problems:
        print("\nProblems:\n" + "\n".join(f"  - {p}" for p in problems))
        return 2
    return 0

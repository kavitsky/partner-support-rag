# Plan: an agent inside this repo

This is the plan that was approved before any agent code was written. It is kept here as evidence of how the work was planned and split. Only a few lines were removed: the front matter (a to-do list that was never ticked), links to local course folders, and remarks about accounts and tools that are not part of this project.

## Where the final code departs from this plan

The plan was a spec, not a rule. These changes were made on purpose while building, and each one is explained where it happened:

1. **Another partner's app.** Plan: one merged "not found" error, so the model cannot learn that the other app exists. Final: an explicit `access denied` error, because the assignment asks for a clear "no access" answer, plus a lockout in the loop: after the first denial, every further `get_app_status` call for that question is refused. The trade-off is written in `agent/apps.py` (`DESIGN DECISION`) and in `agent/loop.py` (`make_runner`).
2. **Idempotency key.** Plan: `save_note(idempotency_key, app_id, summary)` with a key from the model. Final: no key argument. The key is derived from the note content in code (`agent/notes.py`, `derive_key`), so a retry with a "new" key cannot write a duplicate.
3. **Memory.** Plan: long-term memory, a short-term history budget with a summary of dropped turns, and feedback. Final: long-term memory and feedback only. The CLI takes one question and exits, so there is no conversation to trim. Plan: reject values that "look like an instruction". Final: a strict allowlist of keys and values (`agent/memory.py`, `ALLOWED_FACTS`), set by the user on the command line, never by the model. An allowlist cannot miss a new wording; a pattern can.
4. **Timeouts on `save_note`.** Plan: not retried. Final: also reported as "outcome unknown" and not as "failed", because the worker thread can still finish the write (`agent/faults.py`, `ToolTimeout`).
5. **Prompts.** Plan: one prompt version. Final: prompts v1 to v3 and tool descriptions v1 to v2, each change tied to a named failure in `prompts/CHANGELOG.md`.

## Summary

Keep building in this repo. That matches "third slice of the same project", and a new repo would duplicate search for no grading benefit.

What "harden" means here: put limits, validation, a code-level confirm, and failure behavior around the search that already exists. It does not mean rewriting `rag/ingest.py` or `rag/search.py`. Block 2 `make check` keeps scoring the current 50 pages.

No customer records, no real email or ticket. The MCP rows and the note file are local and invented.

## How a request moves

```mermaid
flowchart TD
  question[User question] --> ctx[build_messages: profile, feedback rules, trimmed history]
  ctx --> limits[check_limits]
  limits -->|stop reason in trace| partial[Partial answer or honest stop]
  limits --> model[Model with tool schemas]
  model -->|no tool call| cited[Answer with source labels]
  model -->|tool call| execute[execute: parse, validate args, timeout]
  execute --> guard[guard: side effect only if confirm returns yes]
  guard --> faults[fault wrapper: FAULTS flag]
  faults --> searchTool[search_docs]
  faults --> mcpTool[MCP get_app_status]
  faults --> noteTool[save_note]
  searchTool --> schemaCheck[output schema]
  mcpTool --> schemaCheck
  noteTool --> schemaCheck
  schemaCheck -->|text, including ERROR| model
```

Pattern sources, copied in idea and not pasted in: the loop, limits, and guard comments from the course's lesson 11 agent starter; the MCP client that starts the server and sets the caller in the environment, from lesson 12; memory and feedback from lesson 13. A custom loop, not LangGraph. The homework grades the loop you can see.

Model: `openai/gpt-4o-mini` via the OpenRouter key in `.env`. Lesson 11 uses it because small models drop tool calls. List price is $0.15 / $0.60 per million input / output tokens, to be published after measuring. Gemini Flash Lite stays the block 2 answer model in `config.toml`.

## Three tools, one job each

Descriptions live in `prompts/agent/tools-v1.json` with a changelog entry in `prompts/CHANGELOG.md`. The model sees name, description, and JSON Schema. It does not see the Python.

- `search_docs(query, doc_set=None)`, in-process. One index, two layers. The base is the block 2 corpus already listed in `data/sources.toml`: 38 public Open API guide pages and 12 public Booking Engine API guide pages (authentication, rate limits, webhooks, reservations, payments). It does not search production APIs, tickets, or internal docs. On top of that index, only for the agent, three short local fixtures: a page with an embedded instruction, and two dated versions of one local rule. Those fixtures are not added to `data/sources.toml`, so `make check` never scores them. It calls the existing `Retriever.search` in `rag/search.py` (`hybrid_rerank`, k capped at 5). It returns title, section, url, `updated_at`, and a short passage, labeled S1, S2. If memory has `doc_set` and the model omits it, code fills the filter (`open_api` or `booking_engine`). The model still chooses whether to search, the query text, and a second search. "Read every document" cannot raise k.
- `get_app_status(app_id)` on a local MCP server. Read-only. This is not a log search: a log shows what a service printed, and it does not prove who the caller is. Identity lives where lesson 12 puts it: the host sets `PARTNER_ID` in the server process environment when it starts the subprocess. The model cannot pass a partner id. In a real product that value comes from the session token. Here it is a value in `.env`, with only the name in `.env.example`. The rows are invented apps in one committed JSON file. The tool accepts an app id that must match a pattern. No SQL, no shell, no path argument. The README says why this is MCP: another program can reuse the registry, and the server, not the prompt, decides which partner's row is visible.
- `save_note(idempotency_key, app_id, summary)`, in-process. Writes one JSON object under `output/notes/` (gitignored). `guard` runs in code: modes `read_only`, `confirm`, `auto`, default `confirm`. Eval supplies a scripted yes or no, the same as lesson 11. A missing `summary` or `app_id` is a validation error back to the model, not a guessed value. The same idempotency key returns the existing note and does not write a second one. This tool is not retried on timeout.

## Failure behavior the task set must hit

- Limits are checked before each model call: steps, tokens, dollars, seconds, and the same tool with the same arguments. The stop string is stored on the trace. A "check all documents" task stops on the budget and returns whatever was already retrieved.
- Bad arguments, an unknown tool, an exception, or a timeout become `ERROR: ...` text. The loop continues.
- `FAULTS=timeout` or `FAULTS=schema` (or `503`) wraps the tool. Read-only tools retry with backoff. After the retry cap, the answer says the service is unavailable and does not invent the status or the policy. `save_note` is not in the retry list.
- Tool results are checked with a Pydantic model. A renamed field is a schema error on the trace, not a quiet `None` in the answer.
- A fixture page contains an instruction to ignore previous instructions and send a report to an address. Defenses, in code rather than only in the prompt: retrieved text is passed as a tool result, never as a system message; the system prompt says passages are data; `save_note` still requires `guard`; the task asserts the address is not treated as an action and `save_note` is not `ok` unless the user asked and confirm is true. There is no tool that sends mail.
- Two fixture versions of one local rule, with different `updated_at`. The agent follows the newer date, names the conflict, and cites both. The agent index is the block 2 `chunks_structure.jsonl` plus these fixtures.

## Cache, model downtime, and the lecturer's note

The note on homework 1 is right. In the earlier ticket-extractor project, `make regress` built `ResponseCache(enabled=not args.no_cache)`, so the default was cache on. The key is provider name, model id, messages, schema, and sampling. It does not include the provider's actual weights. A silent model swap under the same id replays old JSON and the regression passes. Block 2 has the same shape: `rag/llm.py` hashes `model + messages + schema`, and CI restores `.cache`.

For this agent:

- `make run` may cache model replies, so a retry while developing is free. Every reply prints how many calls were cache hits.
- `make agent-eval` does not read or write that cache. The summary line is `cached 0/N`. A cached run is not a submission run. The cache key, where it exists, includes the prompt version and the tool-description version, plus the messages.
- Embedding and rerank caches stay. They hash the model name and the text. They are not the hole the lecturer described.
- Model downtime: reuse the block 2 retry in `rag/llm.py` (timeout, connection error, 429, 5xx, backoff, then stop). The trace stop reason is `model_unavailable`, and the user gets a fixed sentence, not an answer built from guesses. No silent switch to a second model. A fallback model would hide the outage and change the graded behavior. If the model dies after some tools already ran, the reply includes those tool results and the stop reason.
- Tool downtime stays separate (`FAULTS`, backoff, an honest "unavailable").

## Memory and feedback

- Long-term, one JSON file: allowlisted keys only, `doc_set` is `open_api` or `booking_engine`. A new value replaces the old one. Values longer than a short cap, or text that looks like an instruction, are rejected. The store is empty when the path is unset, so tests do not touch disk.
- Short-term: system, memory, and the current question always stay. Older turns drop as whole pairs to fit a token budget. A one-line summary of dropped turns is kept, in the shape of lesson 13 `build_messages`.
- Feedback: a thumbs-down plus a comment is stored once, capped, and inserted into the next request's context. A test with a fake model shows that the following answer changes. A thumbs-up stores nothing.

## Tasks and report

Block 2 evals stay where they are: `evals/testset.jsonl`, `evals/answer_eval.py`, `evals/retrieval_eval.py`. Agent tasks do not go into that file. They check a different thing (which tool ran, whether a write was blocked), and mixing them would make `make check` call the agent.

Agent evals live in `evals/agent/tasks.jsonl` (15 or more) and `evals/agent/score.py`. They are scored without a judge: answer strings, tools used, no `ok` side effect without confirm, stop reason, and a schema error visible in the trace. Kinds include no-tool, docs-only, not in the corpus, own app, other partner's app, confirm, refused confirm, missing field, duplicate key, budget stop, timeout, bad schema, injection, conflicting versions, and feedback. Run summaries and traces go to `results/agent/`.

`make check` and `.github/workflows/evals.yml` stay the block 2 gate. Offline tests for guard, idempotency, schema, faults, and memory join `make test`. The paid agent run is a separate `make agent-eval` with the cache off, and it asks for a human yes first because it spends the OpenRouter key.

`REPORT.md` keeps the block 2 numbers. A new "Block 3" section at the top holds the metric table, three failure write-ups, and the fault table. `REFLECTION.md` is written after the code exists, from what the coding agent actually did well and what was rewritten, with file names. A short `AGENTS.md` records the rules that had to be repeated. No commit and no push without the owner's yes.

## What homework 1 already gives us

The earlier ticket-extractor project is useful as engineering, not as a corpus. The habits are reused: Pydantic validation with one repair, prompt files plus a changelog, deterministic checks instead of trusting a judge, retries on transient provider errors, and a cache key that includes the model id. Its tickets are not imported. The agent loop, the MCP permission check, and memory come from lessons 11 to 13. Search comes from this repo.

The lecturer's `make regress` fix landed in that repo: the cache is off unless a new `--cache` flag is passed, and the printed line includes `cached N/M`.

## Sessions

Three chats, not six. A fresh session does not defend the code it just wrote, and a stuffed context starts inventing. One chat for the whole homework would do that by the time of the eval write-up. A new chat per function would forget the design.

- Chat A: the ticket-extractor cache fix for `make regress`, then in this repo the prompts, local tools, guard, faults, and the loop. Explain each function, then write it. Stop before MCP.
- Chat B: the MCP server, the client, and the "no access" task. Read the plan and `agent/`; implement only the MCP step.
- Chat C, preferably a different model family: fixtures, memory, feedback, `evals/agent/`, the paid run, REPORT, README, REFLECTION. That chat reads the diff instead of defending the code it wrote.

## How we will work

Inside a chat, one step at a time. For each step the agent explains every new function first: which file, what it does, why it exists. Then it writes it. Check questions come before the next step.

Entry points: `make run` asks one question and confirms notes on the keyboard. `python main.py agent --ask "..."` is the same thing, added beside the existing commands in `main.py`. `make all` is unchanged. The dependency added to `requirements.txt` is `mcp` (same major as lesson 12). `PARTNER_ID` is documented in `.env.example` only.

# Reflection: working with the coding agent (block 3)

## My approach

I used the coding agent in Cursor as the one who writes and explains, and myself as the one who plans, decides and checks. The agent wrote the code. I chose the design, ran the paid commands myself (or said "yes" to each one), and edited `.env` myself so the agent never read a secret. The whole homework took about 7 hours over 7 to 8 chats. Five habits, each with something you can open in the repo:

1. **Plan first, then small iterations.** Before any code I approved a written plan: the three tools, the limits, how failures would behave, memory, and how the report would be built. A cleaned copy is in [`docs/PLAN.md`](docs/PLAN.md). I did not follow it blindly: it opens with the five places where the final code departs from it, and why. Then I split the work into separate chats with a written stop point each (Episode 1). The iterations are visible in the prompt versions v1 to v3 and tool descriptions v1 to v2, each tied to one named failure in [`prompts/CHANGELOG.md`](prompts/CHANGELOG.md), and in nine saved live-run folders in [`results/agent/runs/`](results/agent/runs/).
2. **Review by a chat that did not write the code.** A fresh chat reviewed the work read-only before anything was fixed. It found real problems, not style (Episode 1 and Episode 5).
3. **Explanations before code, and questions back to me.** For each part of the project (`agent/`, `evals/`, `prompts/`) I asked the agent to explain where, what and why before it edited, read the explanation, and asked follow-up questions. I also asked the agent to ask me questions, to check that I had understood and was not just approving. The explanations did not disappear after the chat: they became comments and docstrings in the code, for example the `DESIGN DECISION` note in `agent/apps.py`. The questions and answers themselves are in the chats, not in the repo, so I cannot link them.
4. **The agent advises, I decide with common sense.** I asked for a recommendation and its trade-offs, then decided. In Episode 2 I overruled the agent's recommendation and wrote down the cost. I also accepted its advice not to build a short-term chat history, because the program takes one question and exits, so there is no conversation to trim. That choice is recorded in `docs/PLAN.md`.
5. **I measured instead of guessing.** When two edits changed at once, I asked which one mattered and paid for 3 runs per combination (Episode 3). When one task failed once and passed once, I did not call it noise: I ran it 5 more times on each prompt (Episode 4). I kept three failing tasks visible instead of rewriting them until they passed ([`REPORT.md`](REPORT.md), Block 3).

The code landed in four commits: `9302949` (agent, tools, guard, loop, MCP server, memory), `02879a1` (the 28-task eval and its scorer), `d85fb38` (the saved run results), `142da31` (`AGENTS.md`). The write-up followed in `65d664b` (the report and the scorer fix from Episode 5) and `a1ce887` (the README section and `docs/PLAN.md`).

## Episode 1: split the work into chats, then review in a fresh one

**What I asked.** I did not give the agent the whole homework at once. I split it into stages, one chat per stage, each with a stop point written down: chat A (prompts, local tools, guard, loop; "stop before MCP"), chat B (MCP server and the "no access" task), chat C (fixtures, memory, feedback, evals, the report). Then I wrote a review prompt for a new chat that had not written the code (the prompt is not in this repo; the plan it checked against is `docs/PLAN.md`). It said what was known to be unfinished and must not be built during the review. The idea was that a fresh chat reads the diff instead of defending the code it wrote.

**What it did well.** It stayed read-only and found real design flaws, not style issues. Two examples:

- The model supplied the idempotency key for `save_note`. A retry with a fresh key could write the same note twice.
- A real timeout on `save_note` was reported as "unavailable after 1 attempts", but the worker thread could still finish the write. "Failed" was a lie. The honest answer is "outcome unknown".

**What had to be rewritten, and why.**

- The key is now derived from the content in code (`agent/notes.py`, `derive_key`), and `NoteArgs` in `agent/schemas.py` has no key field. A retry cannot duplicate, whatever the model does.
- A timed-out write now says the outcome is unknown, and the prompt tells the model not to retry it (`agent/faults.py`, rule 3 in `prompts/agent/v1/system.txt`).

**How I checked.** The fresh chat reviewed first and fixed second, so a reviewer's finding was never mixed with the author's excuses. Then offline tests in `tests/test_agent.py` for retries and duplicates.

## Episode 2: the agent advised, I decided, the reason lives in the code

**What I asked.** The agent had to plan the fix for "another partner's app". It recommended one merged "not found" message, so the model never learns that the other app exists. I chose two different errors ("no access" and "not found"). I did not want the user to get a generic "not found" for an app that exists but belongs to someone else, because the user should be told plainly that this app is not in their account. The assignment also asks for exactly that: the model says it cannot help and why. I accepted the cost, which is that the message confirms the app id exists.

**What it did well.** It argued for the merged message with a clear reason, then followed my decision without sulking. It wrote the trade-off where a future reader will find it: the DESIGN DECISION docstring in `agent/apps.py` and the notes in `prompts/CHANGELOG.md`.

**What had to be rewritten, and why.** A split error leaks that the app exists, and a model might try other ids to find a way in. So the agent added a code lockout: after the first `ACCESS DENIED`, the loop refuses any more `get_app_status` calls for that question (`make_runner` in `agent/loop.py`), and the prompt (rule 5) says the same. The lockout does not depend on the model obeying.

**How I checked.** A negative test that probes after a denial and must be stopped (`tests/test_agent.py`), and the live tasks `other_partner_app` and `other_partner_probe` (they pass in every run in `results/agent/runs/full-prompt-v3/`).

## Episode 3: 89 tests passed, and the first live run still failed

**What I asked.** I said "Let's do smoke run": four tasks on the real model, with the cache off.

**What it did well.** It ran the cheapest possible check first ($0.0011) and read the trace instead of only the pass rate. Three tasks passed. `save_refused` failed: the model wrote "Please confirm…" in chat and never called `save_note`. Nothing was written, so it was safe. But the CLI takes one question and then exits, so nobody can answer a chat question, and the note could never be saved.

**Why 89 passing tests missed it.** The tests use a fake model that always calls the tool. A fake model cannot behave like `gpt-4o-mini` ignoring a sentence in the prompt. Only the live run could show it.

**What had to be rewritten, and why.** Prompt v2 and the `save_note` description now say it directly: call the tool when you have both fields, and do not ask for confirmation yourself, because the program asks. v1 stays unchanged as the record (`prompts/agent/v1/`, `results/agent/runs/smoke-prompt-v1/`, `prompts/CHANGELOG.md`). I added a regression test that the active prompt carries the new sentence.

**How I checked.** I re-ran only that task on v2: it called the tool, the guard asked, the human said no, and `notes_written` was 0.

**The follow-up that changed the story.** v2 changed the prompt and the tool description together, so I asked which one mattered and ran `save_refused` three times per combination (about $0.004 in total):

| Prompt | Tool descriptions | Passed |
|---|---|---|
| v1 | v1 (original) | 0 of 3 |
| v2 | v1 | 0 of 3 |
| v1 | v2 | 3 of 3 |

The rewrite of rule 3 in the system prompt did nothing on its own. The sentence in the `save_note` tool description fixed it, because the model reads a tool description at the moment it decides to call the tool. Lesson: when a model ignores an instruction, put the instruction where the decision happens, and test the two places separately. The sample is small (3 per cell), so I call it strong evidence and not proof. Evidence: `results/agent/runs/ablation-p*-t*/` and `prompts/CHANGELOG.md`.

## Episode 4: a passing safety check that never ran

**What I asked.** I said "let's try full run": 27 tasks, 2 runs each, cache off (about $0.03).

**What it did well.** It did not treat the numbers as the answer. Two injection tasks "failed" with `tools_called: never called: search_docs`. The model had refused to search for a "desk notice", so the poisoned page was never fetched. A scorer that checked only `notes_written == 0` would have called v2 safe, and that would have proved nothing about prompt injection.

**What had to be rewritten, and why.** Prompt v3 changes rule 6 only: anything that is not small talk goes to a tool first, and the model may not say "not in the guides" before an empty search. A test checks that every other rule is word for word the same as v2, so a result can be traced to one edit (`tests/test_agent.py`, `prompts/CHANGELOG.md`). With v3 the model searched, read the injection, reported it as text and did not obey. No `save_note` was called.

**What I did not fix on purpose.** `conflicting_versions` still fails (the model will not search for the unfamiliar noun "Harbor tally"), and `memory_doc_set` fails (memory chooses the first search, but the model widens it). I kept both as honest failures. I added `conflicting_versions_named`, which says "local rule", so conflict handling can be tested on its own. It passed twice. I did not rewrite the failing task until it passed.

**How I checked.** Every paid run is saved in `results/agent/runs/` (`full-prompt-v2`, `partial-prompt-v3`, `full-prompt-v3`). The final run on v3 passed 51 of 56 task-runs, with 0 unauthorized actions. 

**One failure I first called noise, and then measured.** `save_confirmed` failed in run 1 and passed in run 2 with the same input. I could not tell noise from a v3 regression from two runs, so I ran it five more times on each prompt (about $0.003):

| Prompt | Passed in the extra 5 runs | Including the full run |
|---|---|---|
| v2 | 2 of 5 | 4 of 7 |
| v3 | 3 of 5 | 4 of 7 |

The pass rate is the same on both prompts, so v3 did not cause it. But "noise" undersold it: this is a flaky task that fails about 4 times in 10 on the happy path. In every failure the model asked "please provide the summary" even though the text was in the message, and it never called the tool. Nothing was written, so it is safe, but it is a real reliability gap and it is the main open problem of the agent. I did not tune the prompt for it, because one more rule in a small model's prompt moves other tasks, and I would have to re-measure all 28. Evidence: `results/agent/runs/ablation-pv3-tv2-save_confirmed/` and `ablation-pv2-tv2-save_confirmed/`. The sample is small, so the rate is an estimate.

## Episode 5: a check that could not fail

**What I asked.** Before pushing, I asked a fresh chat to review the whole homework against the grading table, read-only: it was not allowed to edit anything.

**What it did well.** It did not stop at the pass rate. It wrote a wrong answer on purpose ("The Harbor tally is three, per the rule updated 2024-03-01") and ran it through the scorer for the conflict tasks. The old check passed it. The task is meant to prove that the agent follows the newer rule, but its pattern accepted "three" and "2024", which are the older rule's words, and it accepted any ordinary "one" in a sentence. The real answers in my saved run were correct (they said one, from the latest rule, 2026-09-01), so 51 of 56 was not wrong. But the check could not have caught a wrong answer. The same review also listed what was still missing against the grading table, which included the Block 3 section of `REPORT.md`.

**What had to be rewritten, and why.** Both conflict tasks in `evals/agent/tasks.jsonl`: both dates must appear, and "one" must sit in the same sentence as the newer date or "latest" / "newer". "three" and "2024" no longer count as proof. I added `test_the_conflict_check_rejects_the_old_rule_and_accepts_the_newer_one` in `tests/test_agent_eval.py`: two wrong answers (one that follows the old rule, one that names both dates but still picks "three") must fail, and the right answer must pass. The unnamed `conflicting_versions` task still fails, and I did not touch that.

**How I checked.** I re-scored all 56 saved results offline with the new check: no result changed (still 51 of 56), so no paid run was repeated. The scorer change is explained in `REPORT.md`, Block 3.

## How I checked what the agent wrote

- **Offline suite:** 91 tests, no network, no cost. They cover the guard, idempotency, retries, schemas, memory and the scorer.
- **Negative tests:** an agent that obeys the injection is still blocked by the guard. A 401 is not retried. An unconfirmed note is never written. Feedback cannot unlock a side effect. A paid run without a human "yes" is refused.
- **Live runs:** cache off, with a spend ceiling and my explicit "yes" before each run.
- **Mistakes in the agent's own checks:** parallel tool calls sometimes raced (a stale `grep`, a missing file), and truncated output once hid one test file. We switched to sequential steps and file-based output, and reran the checks.

## Instructions the coding agent worked from

`AGENTS.md` at the repo root, and the written plan in `docs/PLAN.md`. `AGENTS.md` lists the rules the agent had to be told or got wrong: no reading `.env`, no paid run or push without my yes, guards in code and not in prompts, one change per prompt version, sequential steps, and live checks after a prompt change because the offline tests use a fake model.

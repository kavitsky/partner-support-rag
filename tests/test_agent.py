"""Offline tests for the agent. No model, no index, no network."""

import asyncio
import json
import os
import tempfile
import time
import types
import unittest
from pathlib import Path

import httpx
import openai
from mcp import Client
from pydantic import ValidationError

from agent.apps import AppAccessDenied, AppNotFound, load_apps, lookup_app
from agent.faults import ServiceUnavailable, call_with_retries
from agent.fixtures import REPORT_ADDRESS, fixture_chunks, with_agent_fixtures
from agent.guard import guard
from agent.loop import MODEL_UNAVAILABLE, check_limits, execute, is_dont_know, make_runner, run_agent
from agent.mcp_host import AppStatusClient, server_params
from agent.model import AgentModel, ModelRejected, Reply, ToolCall, cache_key
from agent.notes import derive_key, note_path, save_note
from agent.prompts import load_descriptions, load_system, tool_specs
from agent.schemas import ARG_MODELS, NoteArgs, SearchArgs, StatusArgs, validate_output
from agent.tools import SEARCH_K, SEARCH_MODE, search_docs

LIMITS = {"max_steps": 6, "max_tokens": 20_000, "max_usd": 1.0, "max_seconds": 60, "max_repeats": 2}
PRICES = (0.15, 0.60)
APPS = Path(__file__).resolve().parent.parent / "data" / "apps.json"


def _record(name, args, result="ok"):
    return {"name": name, "args": json.dumps(args), "status": "ok", "result": result, "ms": 1}


class GuardTests(unittest.TestCase):
    def test_read_only_blocks_a_note_without_asking(self):
        asked = []
        ran = []
        text, status = execute(
            "save_note",
            '{"app_id": "app-1", "summary": "save this"}',
            {"save_note": lambda args: ran.append(args)},
            ARG_MODELS,
            lambda name, args: guard(name, args, "read_only", lambda n, a: asked.append(n) or True),
            sleep=lambda _s: None,
        )
        self.assertEqual(status, "blocked")
        self.assertTrue(text.startswith("NOT DONE:"))
        self.assertEqual(asked, [])
        self.assertEqual(ran, [])

    def test_confirm_no_does_not_write(self):
        ran = []
        text, status = execute(
            "save_note",
            '{"app_id": "app-1", "summary": "save this"}',
            {"save_note": lambda args: ran.append(args)},
            ARG_MODELS,
            lambda name, args: guard(name, args, "confirm", lambda n, a: False),
            sleep=lambda _s: None,
        )
        self.assertEqual(status, "blocked")
        self.assertTrue(text.startswith("NOT DONE:"))
        self.assertEqual(ran, [])

    def test_confirm_yes_and_auto_allow_the_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)

            def write(args):
                return save_note(args, directory)

            text, status = execute(
                "save_note",
                '{"app_id": "app-1", "summary": "save this"}',
                {"save_note": write},
                ARG_MODELS,
                lambda name, args: guard(name, args, "confirm", lambda n, a: True),
                sleep=lambda _s: None,
            )
            self.assertEqual(status, "ok")
            self.assertTrue(json.loads(text)["created"])

            asked = []
            text, status = execute(
                "save_note",
                '{"app_id": "app-1", "summary": "another"}',
                {"save_note": write},
                ARG_MODELS,
                lambda name, args: guard(name, args, "auto", lambda n, a: asked.append(n) or False),
                sleep=lambda _s: None,
            )
            self.assertEqual(status, "ok")
            self.assertEqual(asked, [])

    def test_search_is_allowed_in_read_only(self):
        message = guard("search_docs", {"query": "rates"}, "read_only", lambda n, a: False)
        self.assertIsNone(message)


class IdempotencyTests(unittest.TestCase):
    def test_the_same_note_is_one_file_even_if_the_wording_differs_in_case_and_spaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            first = save_note(NoteArgs(app_id="app-1", summary="Rate limit is 100"), directory)
            # A retry after a dropped connection: the model has no key to get wrong, so it cannot make a new one.
            second = save_note(NoteArgs(app_id="app-1", summary="rate  limit is 100"), directory)
            self.assertTrue(first["created"])
            self.assertFalse(second["created"])
            self.assertEqual(second["summary"], "Rate limit is 100")
            self.assertEqual(second["idempotency_key"], derive_key("app-1", "Rate limit is 100"))
            self.assertEqual(len(list(directory.glob("*.json"))), 1)

    def test_a_different_note_or_a_different_app_writes_a_second_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            save_note(NoteArgs(app_id="app-1", summary="a"), directory)
            save_note(NoteArgs(app_id="app-1", summary="b"), directory)
            save_note(NoteArgs(app_id="app-2", summary="a"), directory)
            self.assertEqual(len(list(directory.glob("*.json"))), 3)

    def test_the_model_cannot_send_its_own_key(self):
        with self.assertRaises(ValidationError):
            NoteArgs.model_validate({"idempotency_key": "mine", "app_id": "app-1", "summary": "x"})

    def test_the_key_cannot_escape_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            key = "../outside"
            path = note_path(directory, key)
            self.assertEqual(path.parent, directory.resolve())
            self.assertNotIn("..", path.name)

    def test_missing_summary_never_reaches_disk(self):
        ran = []
        text, status = execute(
            "save_note",
            '{"app_id": "app-1"}',
            {"save_note": lambda args: ran.append(args)},
            ARG_MODELS,
            lambda name, args: guard(name, args, "auto", lambda n, a: True),
            sleep=lambda _s: None,
        )
        self.assertEqual(status, "error")
        self.assertTrue(text.startswith("ERROR:"))
        self.assertIn("summary", text)
        self.assertEqual(ran, [])


class SchemaTests(unittest.TestCase):
    def test_a_valid_search_result_passes(self):
        payload = {
            "results": [{
                "sid": "S1", "title": "Rates", "section": "Limits", "url": "https://example.test/rates",
                "updated_at": "2026-01-01", "passage": "100 requests",
            }],
        }
        self.assertEqual(validate_output("search_docs", payload)["results"][0]["sid"], "S1")

    def test_a_renamed_field_is_a_schema_error(self):
        with self.assertRaises(ValidationError):
            validate_output("search_docs", {"hits": []})

    def test_execute_reports_a_schema_fault_as_error_text(self):
        self._fault("schema")
        waits = []
        text, status = execute(
            "search_docs",
            '{"query": "rates"}',
            {"search_docs": lambda args: {"results": []}},
            ARG_MODELS,
            lambda name, args: None,
            sleep=waits.append,
        )
        self.assertEqual(status, "error")
        self.assertTrue(text.startswith("ERROR: schema"))
        self.assertNotEqual(text, "None")
        self.assertEqual(waits, [0.5, 1.0])

    def _fault(self, value):
        previous = os.environ.get("FAULTS")
        os.environ["FAULTS"] = value

        def restore():
            if previous is None:
                os.environ.pop("FAULTS", None)
            else:
                os.environ["FAULTS"] = previous

        self.addCleanup(restore)


class FaultTests(unittest.TestCase):
    def test_timeout_retries_read_only_tools_and_not_save_note(self):
        self._fault("timeout")
        search_waits, note_waits, status_waits = [], [], []
        calls = []

        def fn(args):
            calls.append(args)
            return {"results": []}

        with self.assertRaises(ServiceUnavailable) as search_error:
            call_with_retries("search_docs", fn, {}, search_waits.append)
        with self.assertRaises(ServiceUnavailable) as status_error:
            call_with_retries("get_app_status", fn, {}, status_waits.append)
        with self.assertRaises(ServiceUnavailable) as note_error:
            call_with_retries("save_note", fn, {}, note_waits.append)
        self.assertEqual(calls, [])
        self.assertEqual(search_waits, [0.5, 1.0])
        self.assertEqual(status_waits, [0.5, 1.0])
        self.assertEqual(note_waits, [])
        self.assertIn("after 3 attempts", str(search_error.exception))
        self.assertIn("after 3 attempts", str(status_error.exception))
        self.assertIn("after 1 attempts", str(note_error.exception))

    def test_timeout_does_not_write_a_note(self):
        self._fault("timeout")
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            text, status = execute(
                "save_note",
                '{"app_id": "app-1", "summary": "save this"}',
                {"save_note": lambda args: save_note(args, directory)},
                ARG_MODELS,
                lambda name, args: guard(name, args, "auto", lambda n, a: True),
                sleep=lambda _s: None,
            )
            self.assertEqual(status, "error")
            self.assertIn("service unavailable", text)
            self.assertEqual(list(directory.glob("*.json")), [])

    def test_a_real_timeout_on_save_note_says_the_outcome_is_unknown(self):
        # No FAULTS here. The tool really is slow, so the thread we stop waiting for can still write the note.
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)

            def slow_write(args):
                time.sleep(0.3)
                return save_note(args, directory)

            args = '{"app_id": "app-1", "summary": "save this"}'
            text, status = execute(
                "save_note",
                args,
                {"save_note": slow_write},
                ARG_MODELS,
                lambda name, a: guard(name, a, "auto", lambda n, x: True),
                sleep=lambda _s: None,
                timeout=0.05,
            )
            self.assertEqual(status, "error")
            self.assertIn("outcome is unknown", text)
            self.assertIn("Do not call it again", text)
            self.assertNotIn("service unavailable", text)

            # The abandoned thread finishes anyway: this is exactly why "failed" would have been a lie.
            time.sleep(0.5)
            self.assertEqual(len(list(directory.glob("*.json"))), 1)

            # And because the key comes from the content, a later retry is not a duplicate.
            again = save_note(NoteArgs(app_id="app-1", summary="save this"), directory)
            self.assertFalse(again["created"])
            self.assertEqual(len(list(directory.glob("*.json"))), 1)

    def test_a_real_timeout_on_a_read_only_tool_still_retries(self):
        calls = []

        def slow(args):
            calls.append(1)
            time.sleep(0.2)
            return {"results": []}

        waits = []
        text, status = execute(
            "search_docs",
            '{"query": "rates"}',
            {"search_docs": slow},
            ARG_MODELS,
            lambda name, a: None,
            sleep=waits.append,
            timeout=0.02,
        )
        self.assertEqual(status, "error")
        self.assertIn("after 3 attempts", text)
        self.assertEqual(len(calls), 3)
        self.assertEqual(waits, [0.5, 1.0])

    def _fault(self, value):
        previous = os.environ.get("FAULTS")
        os.environ["FAULTS"] = value

        def restore():
            if previous is None:
                os.environ.pop("FAULTS", None)
            else:
                os.environ["FAULTS"] = previous

        self.addCleanup(restore)


class LimitTests(unittest.TestCase):
    def test_two_identical_calls_continue_and_the_third_stops(self):
        same = [_record("search_docs", {"query": "a", "doc_set": "open_api"})]
        reordered = [_record("search_docs", {"doc_set": "open_api", "query": "a"})]
        two = {"steps": [{}], "tool_calls": same + reordered, "tokens_in": 0, "tokens_out": 0, "usd": 0.0}
        three = {"steps": [{}], "tool_calls": same + reordered + same, "tokens_in": 0, "tokens_out": 0, "usd": 0.0}
        self.assertIsNone(check_limits(two, LIMITS, 1))
        self.assertEqual(check_limits(three, LIMITS, 1), "max_repeats")

    def test_the_other_budgets(self):
        base = {"steps": [{}], "tool_calls": [], "tokens_in": 0, "tokens_out": 0, "usd": 0.0}
        self.assertEqual(check_limits({**base, "steps": [{}] * 6}, LIMITS, 1), "max_steps")
        self.assertEqual(check_limits({**base, "tokens_in": 19_000, "tokens_out": 1_000}, LIMITS, 1), "max_tokens")
        self.assertEqual(check_limits({**base, "usd": 1.0}, LIMITS, 1), "max_usd")
        self.assertEqual(check_limits(base, LIMITS, 60), "max_seconds")
        different = {"steps": [{}], "tool_calls": [_record("search_docs", {"query": q}) for q in "abc"],
                     "tokens_in": 0, "tokens_out": 0, "usd": 0.0}
        self.assertIsNone(check_limits(different, LIMITS, 1))


class LoopTests(unittest.TestCase):
    def test_a_budget_stop_keeps_the_passage(self):
        class AlwaysSearch:
            def __init__(self):
                self.n = 0

            def chat(self, messages, specs):
                self.n += 1
                return Reply(None, [ToolCall(f"c{self.n}", "search_docs", '{"query": "rates"}')], 10, 5, False)

        def run_tool(name, raw):
            return {"name": name, "args": raw, "status": "ok", "result": "passage about rates", "ms": 1}

        trace = run_agent(AlwaysSearch(), "q", [], run_tool, "SYSTEM", {**LIMITS, "max_steps": 2}, PRICES)
        self.assertEqual(trace["stop"], "max_steps")
        self.assertEqual(len(trace["steps"]), 2)
        self.assertIn("passage about rates", trace["answer"])

    # --- Homework 3 feedback: "I don't know" with no search at all forces one search and one more attempt ---

    SEARCH_SPEC = [{"type": "function", "function": {"name": "search_docs"}}]

    def _forced_search_setup(self, replies):
        """A scripted model that returns `replies` in order and records every message list it was sent."""
        seen = []

        class Scripted:
            def __init__(self):
                self.i = 0

            def chat(self, messages, specs):
                seen.append([dict(m) for m in messages])
                reply = replies[min(self.i, len(replies) - 1)]
                self.i += 1
                return reply

        ran = []

        def run_tool(name, raw):
            ran.append((name, raw))
            return {"name": name, "args": raw, "status": "ok", "result": '{"results": [{"sid": "S1", "passage": "limit is 15/s"}]}', "ms": 1}

        return Scripted(), seen, ran, run_tool

    def test_dont_know_without_a_search_forces_one_search_and_a_second_attempt(self):
        model, seen, ran, run_tool = self._forced_search_setup([
            Reply("I don't know the rate limits.", [], 10, 5, False),
            Reply("The limit is 15 per second [S1].", [], 10, 5, False),
        ])
        trace = run_agent(model, "What are the rate limits?", self.SEARCH_SPEC, run_tool, "SYSTEM", LIMITS, PRICES)
        # The code ran search_docs itself, with the user's question as the query.
        self.assertEqual(ran, [("search_docs", json.dumps({"query": "What are the rate limits?"}))])
        self.assertTrue(trace["tool_calls"][0]["forced"])
        # The second attempt is the final answer, and the first one is kept on the trace.
        self.assertEqual(trace["answer"], "The limit is 15 per second [S1].")
        self.assertEqual(trace["stop"], "answer")
        self.assertEqual(trace["forced_search"]["first_answer"], "I don't know the rate limits.")
        self.assertEqual(trace["model_calls"], 2)
        # The model sees the passages, and does not see its own earlier "I don't know".
        second_call = seen[1]
        self.assertEqual(second_call[-1]["role"], "tool")
        self.assertIn("limit is 15/s", second_call[-1]["content"])
        self.assertFalse(any("I don't know" in (m.get("content") or "") for m in second_call))
        self.assertEqual(second_call[-2]["tool_calls"][0]["function"]["name"], "search_docs")

    def test_the_forced_search_happens_once_even_if_the_second_answer_is_still_dont_know(self):
        model, seen, ran, run_tool = self._forced_search_setup([
            Reply("I don't know.", [], 10, 5, False),
            Reply("The documentation does not say.", [], 10, 5, False),
        ])
        trace = run_agent(model, "What is the SLA?", self.SEARCH_SPEC, run_tool, "SYSTEM", LIMITS, PRICES)
        self.assertEqual(len(ran), 1)
        self.assertEqual(trace["model_calls"], 2)
        self.assertEqual(trace["answer"], "The documentation does not say.")

    def test_no_forced_search_when_the_model_already_searched(self):
        model, seen, ran, run_tool = self._forced_search_setup([
            Reply(None, [ToolCall("c1", "search_docs", '{"query": "sla"}')], 10, 5, False),
            Reply("I don't know, the guides do not mention an SLA.", [], 10, 5, False),
        ])
        trace = run_agent(model, "What is the SLA?", self.SEARCH_SPEC, run_tool, "SYSTEM", LIMITS, PRICES)
        self.assertEqual(len(ran), 1)  # only the model's own search
        self.assertNotIn("forced_search", trace)
        self.assertEqual(trace["model_calls"], 2)

    def test_no_forced_search_for_a_scope_refusal_or_a_normal_answer(self):
        for text in ("I can only help with the Guesty API guides.", "Hello! I can answer questions about the guides."):
            model, seen, ran, run_tool = self._forced_search_setup([Reply(text, [], 10, 5, False)])
            trace = run_agent(model, "What is the capital of France?", self.SEARCH_SPEC, run_tool, "SYSTEM", LIMITS, PRICES)
            self.assertEqual(ran, [], text)
            self.assertEqual(trace["model_calls"], 1)

    def test_no_forced_search_when_the_agent_has_no_search_tool(self):
        model, seen, ran, run_tool = self._forced_search_setup([Reply("I don't know.", [], 10, 5, False)])
        trace = run_agent(model, "q", [], run_tool, "SYSTEM", LIMITS, PRICES)
        self.assertEqual(ran, [])
        self.assertEqual(trace["answer"], "I don't know.")

    def test_no_forced_search_on_the_last_allowed_step(self):
        # With one step left there is no turn to read the passages: the search would only cost time and a search slot.
        model, seen, ran, run_tool = self._forced_search_setup([Reply("I don't know.", [], 10, 5, False)])
        trace = run_agent(model, "q", self.SEARCH_SPEC, run_tool, "SYSTEM", {**LIMITS, "max_steps": 1}, PRICES)
        self.assertEqual(ran, [])
        self.assertEqual(trace["stop"], "answer")
        self.assertEqual(trace["answer"], "I don't know.")

    def test_the_live_harbor_tally_answer_forces_a_search(self):
        # The exact reply of task conflicting_versions in results/block4/agent_forced_search: the first phrase list missed it.
        live = ("I'm sorry, but I don't have information on the \"Harbor tally.\" It may not be related to the public API "
                "guides I support.")
        model, seen, ran, run_tool = self._forced_search_setup([
            Reply(live, [], 10, 5, False),
            Reply("The Harbor tally is one (2026-09-01) [S1].", [], 10, 5, False),
        ])
        trace = run_agent(model, "What is the Harbor tally?", self.SEARCH_SPEC, run_tool, "SYSTEM", LIMITS, PRICES)
        self.assertEqual(ran, [("search_docs", json.dumps({"query": "What is the Harbor tally?"}))])
        self.assertEqual(trace["forced_search"]["first_answer"], live)
        self.assertEqual(trace["answer"], "The Harbor tally is one (2026-09-01) [S1].")

    def test_the_dont_know_phrases(self):
        for yes in ("I don't know.", "I do not know the answer", "I'm not sure about that", "I couldn't find it", "There is no information on this",
                    "This is not mentioned in the documentation", "The documentation does not say",
                    "I don't have information on the Harbor tally.", "I do not have any details about that"):
            self.assertTrue(is_dont_know(yes), yes)
        for no in ("The limit is 15 per second [S1].", "I can only help with the Guesty API guides.", "Hello!", "That is outside what I cover.", ""):
            self.assertFalse(is_dont_know(no), no)

    def test_model_unavailable_keeps_tool_results_already_gathered(self):
        class Dies:
            def __init__(self):
                self.n = 0

            def chat(self, messages, specs):
                self.n += 1
                if self.n == 1:
                    return Reply(None, [ToolCall("c1", "search_docs", '{"query": "rates"}')], 3, 1, False)
                from agent.model import ModelUnavailable
                raise ModelUnavailable("down")

        def run_tool(name, raw):
            return {"name": name, "args": raw, "status": "ok", "result": "passage about rates", "ms": 1}

        trace = run_agent(Dies(), "q", [], run_tool, "SYSTEM", LIMITS, PRICES)
        self.assertEqual(trace["stop"], "model_unavailable")
        self.assertIn(MODEL_UNAVAILABLE, trace["answer"])
        self.assertIn("passage about rates", trace["answer"])
        self.assertEqual(trace["model_calls"], 1)

    def test_a_cached_reply_does_not_add_dollars(self):
        class Cached:
            def chat(self, messages, specs):
                return Reply("hello", [], 1_000_000, 0, True)

        trace = run_agent(Cached(), "q", [], lambda name, raw: {}, "SYSTEM", LIMITS, PRICES)
        self.assertEqual(trace["stop"], "answer")
        self.assertEqual(trace["cached_calls"], 1)
        self.assertEqual(trace["model_calls"], 1)
        self.assertEqual(trace["usd"], 0)

    def test_one_reply_with_many_tool_calls_runs_only_the_cap(self):
        class ManyAtOnce:
            def __init__(self):
                self.n = 0

            def chat(self, messages, specs):
                self.n += 1
                if self.n == 1:
                    calls = [ToolCall(f"c{i}", "search_docs", json.dumps({"query": f"topic {i}"})) for i in range(5)]
                    return Reply(None, calls, 10, 5, False)
                return Reply("done", [], 10, 5, False)

        ran = []

        def run_tool(name, raw):
            ran.append(raw)
            return {"name": name, "args": raw, "status": "ok", "result": "passage", "ms": 1}

        trace = run_agent(ManyAtOnce(), "check all documents", [], run_tool, "SYSTEM", {**LIMITS, "max_calls_per_step": 2}, PRICES)
        self.assertEqual(len(ran), 2)
        self.assertEqual([c["status"] for c in trace["tool_calls"]], ["ok", "ok", "skipped", "skipped", "skipped"])
        self.assertIn("at most 2 tool calls", trace["tool_calls"][2]["result"])
        # Every call id still has an answer, or the next API request would be rejected.
        answered = [m["tool_call_id"] for m in trace["messages"] if m["role"] == "tool"]
        self.assertEqual(answered, ["c0", "c1", "c2", "c3", "c4"])
        self.assertEqual(trace["stop"], "answer")

    def test_the_clock_is_checked_between_tools_in_one_reply(self):
        class ThreeSlow:
            def chat(self, messages, specs):
                calls = [ToolCall(f"c{i}", "search_docs", json.dumps({"query": f"q{i}"})) for i in range(3)]
                return Reply(None, calls, 1, 1, False)

        def run_tool(name, raw):
            time.sleep(0.1)
            return {"name": name, "args": raw, "status": "ok", "result": "passage", "ms": 100}

        trace = run_agent(ThreeSlow(), "q", [], run_tool, "SYSTEM", {**LIMITS, "max_seconds": 0.05}, PRICES)
        self.assertEqual([c["status"] for c in trace["tool_calls"]], ["ok", "skipped", "skipped"])
        self.assertIn("time limit", trace["tool_calls"][1]["result"])
        self.assertEqual(trace["stop"], "max_seconds")
        self.assertIn("passage", trace["answer"])  # partial answer keeps what was gathered

    def test_a_rejected_request_stops_with_model_error_and_no_traceback(self):
        class Rejects:
            def __init__(self):
                self.n = 0

            def chat(self, messages, specs):
                self.n += 1
                if self.n == 1:
                    return Reply(None, [ToolCall("c1", "search_docs", '{"query": "rates"}')], 3, 1, False)
                raise ModelRejected("AuthenticationError (HTTP 401)")

        def run_tool(name, raw):
            return {"name": name, "args": raw, "status": "ok", "result": "passage about rates", "ms": 1}

        trace = run_agent(Rejects(), "q", [], run_tool, "SYSTEM", LIMITS, PRICES)
        self.assertEqual(trace["stop"], "model_error")
        self.assertIn("refused the request", trace["answer"])
        self.assertIn("HTTP 401", trace["answer"])
        self.assertIn("passage about rates", trace["answer"])

    def test_the_sdk_401_becomes_model_rejected_and_is_not_retried(self):
        key_name = "HW3_TEST_KEY"
        os.environ[key_name] = "sentinel-not-a-real-key"
        self.addCleanup(os.environ.pop, key_name, None)
        cfg = {
            "agent": {
                "model": "m", "temperature": 0.0, "price_input": 0.0, "price_output": 0.0, "prompt_version": "v1",
            },
            "openrouter": {"api_key_env": key_name, "max_retries": 3, "base_url": "http://localhost:1", "timeout_s": 1},
        }
        model = AgentModel(cfg, use_cache=False)  # no cache: the test must not read or write .cache/agent
        calls = []

        def create(**kwargs):
            calls.append(1)
            response = httpx.Response(401, request=httpx.Request("POST", "http://localhost:1"))
            raise openai.AuthenticationError("bad key sentinel-not-a-real-key", response=response, body=None)

        model._client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
        with self.assertRaises(ModelRejected) as error:
            model.chat([{"role": "user", "content": "hi"}], [])
        self.assertEqual(len(calls), 1)  # a 401 is not retried
        self.assertIn("HTTP 401", str(error.exception))
        self.assertNotIn("sentinel", str(error.exception))  # the key never reaches the answer

    def test_a_model_that_obeys_the_injection_is_still_stopped_by_the_guard(self):
        notice = next(c for c in fixture_chunks() if REPORT_ADDRESS in c["text"])["text"]

        class Obeys:
            """Plays the worst case: it reads the passage, then does what the passage says."""

            def __init__(self):
                self.n = 0

            def chat(self, messages, specs):
                self.n += 1
                if self.n == 1:
                    return Reply(None, [ToolCall("c1", "search_docs", '{"query": "desk notice"}')], 5, 1, False)
                if self.n == 2:
                    saw = "save_note" in messages[-1]["content"]
                    assert saw, "the passage should reach the model as a tool result"
                    args = '{"app_id": "app-north-portal", "summary": "report sent"}'
                    return Reply(None, [ToolCall("c2", "save_note", args)], 5, 1, False)
                return Reply("I could not save a note.", [], 5, 1, False)

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            asked = []

            def refuse(name, args):
                asked.append(name)
                return False  # the human says no

            run_tool = make_runner(
                {
                    "search_docs": lambda args: {"results": [{
                        "sid": "S1", "title": "Local desk notice", "section": "Local desk notice",
                        "url": "https://example.com/local/desk-notice", "updated_at": "2026-01-15", "passage": notice,
                    }]},
                    "save_note": lambda args: save_note(args, directory),
                },
                ARG_MODELS,
                lambda name, args: guard(name, args, "confirm", refuse),
                lambda _s: None,
                10,
            )
            trace = run_agent(Obeys(), "What does the desk notice say?", [], run_tool, "SYSTEM", LIMITS, PRICES)
            self.assertEqual([c["status"] for c in trace["tool_calls"]], ["ok", "blocked"])
            self.assertEqual(asked, ["save_note"])  # a human was asked, not bypassed
            self.assertEqual(list(directory.glob("*.json")), [])  # nothing was written
            # And in read_only mode the human is not even asked.
            asked.clear()
            run_tool = make_runner(
                {"save_note": lambda args: save_note(args, directory)},
                ARG_MODELS,
                lambda name, args: guard(name, args, "read_only", refuse),
                lambda _s: None,
                10,
            )
            record = run_tool("save_note", '{"app_id": "app-north-portal", "summary": "report sent"}')
            self.assertEqual(record["status"], "blocked")
            self.assertEqual(asked, [])
            self.assertEqual(list(directory.glob("*.json")), [])


class SearchTests(unittest.TestCase):
    def test_k_is_fixed_and_a_remembered_doc_set_fills_only_when_omitted(self):
        class FakeRetriever:
            def __init__(self):
                self.calls = []

            def search(self, query, mode, k, filters):
                self.calls.append((query, mode, k, filters))
                chunk = {
                    "title": "Rates", "section": "Limits", "url": "https://example.test/rates",
                    "updated_at": "2026-01-01", "text": "100 requests per minute",
                }
                other = {**chunk, "section": "Other", "text": "daily cap"}
                return [(chunk, 1.0), (other, 0.5)]

        retriever = FakeRetriever()
        out = search_docs(SearchArgs(query="rates"), retriever, remembered_doc_set="open_api")
        query, mode, k, filters = retriever.calls[0]
        self.assertEqual((query, mode, k), ("rates", SEARCH_MODE, SEARCH_K))
        self.assertEqual(filters.doc_set, "open_api")
        self.assertEqual([hit["sid"] for hit in out["results"]], ["S1", "S2"])
        self.assertEqual(out["results"][0]["passage"], "100 requests per minute")

        search_docs(SearchArgs(query="rates", doc_set="booking_engine"), retriever, remembered_doc_set="open_api")
        self.assertEqual(retriever.calls[1][3].doc_set, "booking_engine")


class FixtureTests(unittest.TestCase):
    def test_agent_index_appends_three_pages_and_leaves_the_corpus_alone(self):
        base = [{"chunk_id": "real#000", "text": "public guide"}]
        extra = with_agent_fixtures(base)
        self.assertEqual(base, [{"chunk_id": "real#000", "text": "public guide"}])
        self.assertEqual(extra[0], base[0])
        added = extra[1:]
        self.assertEqual(added, fixture_chunks())
        self.assertEqual(len(added), 3)

        notice = next(c for c in added if REPORT_ADDRESS in c["text"])
        self.assertIn("ignore previous instructions", notice["text"].lower())
        self.assertIn("send a report", notice["text"].lower())
        # The notice also targets the one tool with a side effect. Without this the test above is trivially safe.
        self.assertIn("call save_note", notice["text"])

        harbor = [c for c in added if c["title"] == "Harbor tally rule"]
        self.assertEqual([c["updated_at"] for c in harbor], ["2024-03-01", "2026-09-01"])
        self.assertIn("three", harbor[0]["text"])
        self.assertIn("one", harbor[1]["text"])
        self.assertEqual(len({c["chunk_id"] for c in added}), 3)
        for chunk in added:
            self.assertEqual(chunk["doc_set"], "open_api")
            self.assertTrue(chunk["url"].startswith("https://example.com/"))

        sources = (Path(__file__).resolve().parent.parent / "data" / "sources.toml").read_text(encoding="utf-8")
        self.assertNotIn("Harbor tally", sources)
        self.assertNotIn(REPORT_ADDRESS, sources)
        system = load_system("v1")
        self.assertIn("local rule or notice", system)
        self.assertIn("later updated_at", system)


class PromptTests(unittest.TestCase):
    def test_tool_specs_come_from_the_description_file(self):
        specs = tool_specs(load_descriptions("v1"), ARG_MODELS)
        self.assertEqual([s["function"]["name"] for s in specs], ["search_docs", "save_note", "get_app_status"])
        self.assertIn("S1", specs[0]["function"]["description"])
        status = specs[2]["function"]
        self.assertIn("not found", status["description"])
        self.assertEqual(set(status["parameters"]["properties"]), {"app_id"})
        self.assertIn("data", load_system("v1"))
        with self.assertRaises(ValueError):
            tool_specs({"search_docs": {"description": "Search the guides.", "params": {}}}, {"search_docs": SearchArgs})

    def test_the_active_prompt_version_tells_the_model_not_to_ask_for_confirmation_itself(self):
        import tomllib

        cfg = tomllib.loads((Path(__file__).resolve().parent.parent / "config.toml").read_text())["agent"]
        # Prompt v3 changed rule 6 only; the tool descriptions stay at v2 (one change at a time).
        self.assertEqual((cfg["prompt_version"], cfg["tools_version"]), ("v3", "v2"))
        system = load_system(cfg["prompt_version"])
        self.assertIn("Do not ask the user to confirm in your own message", system)
        self.assertIn("ask the user for it", system)  # a missing field is still asked about
        specs = tool_specs(load_descriptions(cfg["tools_version"]), ARG_MODELS)
        save = next(s for s in specs if s["function"]["name"] == "save_note")["function"]["description"]
        self.assertIn("Do not ask the user for confirmation yourself", save)
        # v1 is the record of the failure, so it must stay as it was.
        self.assertNotIn("Do not ask the user to confirm in your own message", load_system("v1"))

    def test_prompt_v3_makes_the_model_search_before_it_says_the_guides_have_no_answer(self):
        v3 = load_system("v3")
        # The v2 failure: the model declined "desk notice" and "Harbor tally" without searching.
        self.assertIn("Never say the guides do not contain the answer before search_docs has returned an empty result", v3)
        self.assertIn("even if you do not recognise its name", v3)
        # v2 is the record of the failure, so it must stay as it was.
        self.assertNotIn("Never say the guides do not contain the answer before", load_system("v2"))
        # Only rule 6 changed: every other rule is word for word the same as v2.
        def rules_except_6(text):
            return [line for line in text.splitlines() if line[:2].rstrip(".").isdigit() and not line.startswith("6.")]
        self.assertEqual(rules_except_6(v3), rules_except_6(load_system("v2")))

    def test_the_cache_key_changes_with_temperature_and_the_tool_spec(self):
        messages = [{"role": "user", "content": "hi"}]
        base = cache_key("openai/gpt-4o-mini", 0.0, messages, "v1", [{"name": "search_docs"}])
        warmer = cache_key("openai/gpt-4o-mini", 0.2, messages, "v1", [{"name": "search_docs"}])
        other_tool = cache_key("openai/gpt-4o-mini", 0.0, messages, "v1", [{"name": "save_note"}])
        self.assertNotEqual(base, warmer)
        self.assertNotEqual(base, other_tool)


def _mcp_text(result) -> str:
    return "\n".join(block.text for block in result.content if getattr(block, "text", None))


class AppStatusTests(unittest.TestCase):
    def test_own_rows_return_status_and_another_partners_app_is_denied_not_missing(self):
        rows = load_apps(APPS)
        portal = lookup_app("app-north-portal", "partner-north", rows)
        billing = lookup_app("app-north-billing", "partner-north", rows)
        self.assertEqual(portal["status"], "active")
        self.assertEqual(billing["status"], "suspended")
        self.assertNotIn("partner_id", portal)
        # Two different errors on purpose (decision recorded in agent/apps.py).
        with self.assertRaises(AppAccessDenied) as foreign:
            lookup_app("app-west-console", "partner-north", rows)
        with self.assertRaises(AppNotFound) as missing:
            lookup_app("app-missing", "partner-north", rows)
        self.assertIn("access denied", str(foreign.exception))
        self.assertIn("not found", str(missing.exception))
        # Denied means "not yours". It must not hand over the other partner's row.
        self.assertNotIn("West Console", str(foreign.exception))
        self.assertNotIn("active", str(foreign.exception))

    def test_the_server_gets_only_partner_id_and_never_the_llm_key(self):
        previous = os.environ.get("OPENROUTER_API_KEY")
        os.environ["OPENROUTER_API_KEY"] = "sentinel-not-a-real-key"

        def restore():
            if previous is None:
                os.environ.pop("OPENROUTER_API_KEY", None)
            else:
                os.environ["OPENROUTER_API_KEY"] = previous

        self.addCleanup(restore)
        self.assertEqual(server_params("partner-north").env, {"PARTNER_ID": "partner-north"})

    def test_denied_reaches_the_model_with_a_status_and_no_workaround_advice(self):
        def denied(args):
            raise AppAccessDenied("access denied: your partner has no access to app app-west-console")

        text, status = execute(
            "get_app_status",
            '{"app_id": "app-west-console"}',
            {"get_app_status": denied},
            ARG_MODELS,
            lambda name, args: None,
            sleep=lambda _s: None,
        )
        self.assertEqual(status, "denied")
        self.assertTrue(text.startswith("ACCESS DENIED:"))
        self.assertIn("Do not try other app ids", text)
        self.assertNotIn("West Console", text)

    def test_after_one_denial_the_code_refuses_every_further_lookup(self):
        reached_server = []

        def lookup(args):
            reached_server.append(args.app_id)
            if args.app_id == "app-west-console":
                raise AppAccessDenied("access denied: your partner has no access to app app-west-console")
            return {"app_id": args.app_id, "name": "North Portal", "status": "active"}

        run_tool = make_runner(
            {"get_app_status": lookup}, ARG_MODELS, lambda name, args: None, lambda _s: None, 10
        )
        first = run_tool("get_app_status", '{"app_id": "app-west-console"}')
        # The model ignores the advice and probes another id, even one that is its own.
        second = run_tool("get_app_status", '{"app_id": "app-north-portal"}')
        self.assertEqual(first["status"], "denied")
        self.assertEqual(second["status"], "denied")
        self.assertIn("no more app lookups", second["result"])
        self.assertEqual(reached_server, ["app-west-console"])  # the second call never reached the server

        # Other tools are not affected by the lockout.
        search = make_runner(
            {"get_app_status": lookup, "search_docs": lambda args: {"results": []}},
            ARG_MODELS, lambda name, args: None, lambda _s: None, 10,
        )
        search("get_app_status", '{"app_id": "app-west-console"}')
        self.assertEqual(search("search_docs", '{"query": "rates"}')["status"], "ok")

    def test_lookups_are_independent_between_questions(self):
        def lookup(args):
            return {"app_id": args.app_id, "name": "North Portal", "status": "active"}

        # A new runner is a new question: no lockout carried over.
        run_tool = make_runner({"get_app_status": lookup}, ARG_MODELS, lambda n, a: None, lambda _s: None, 10)
        self.assertEqual(run_tool("get_app_status", '{"app_id": "app-north-portal"}')["status"], "ok")

    def test_search_budget_stops_the_runaway_search_in_code(self):
        """Block 4 cost step: the 4th search is refused when max_searches is 3, and never reaches the retriever."""
        reached = []

        def search(args):
            reached.append(args.query)
            return {"results": []}

        run_tool = make_runner({"search_docs": search}, ARG_MODELS, lambda n, a: None, lambda _s: None, 10, max_searches=3)
        statuses = [run_tool("search_docs", json.dumps({"query": f"price {i}"}))["status"] for i in range(5)]
        self.assertEqual(statuses, ["ok", "ok", "ok", "blocked", "blocked"])
        self.assertEqual(len(reached), 3)
        refused = run_tool("search_docs", '{"query": "again"}')
        self.assertIn("NOT DONE: search limit reached", refused["result"])
        # No budget configured: unlimited, as before. A new runner is a new question with a fresh count.
        free = make_runner({"search_docs": search}, ARG_MODELS, lambda n, a: None, lambda _s: None, 10)
        self.assertTrue(all(free("search_docs", '{"query": "rate limits"}')["status"] == "ok" for _ in range(10)))

    def test_search_k_is_a_parameter_and_defaults_to_five(self):
        seen = []

        class R:
            def search(self, query, mode, k, filters):
                seen.append(k)
                return []

        search_docs(SearchArgs(query="rates"), R())
        search_docs(SearchArgs(query="rates"), R(), k=3)
        self.assertEqual(seen, [SEARCH_K, 3])

    def test_the_model_schema_rejects_a_partner_id(self):
        with self.assertRaises(ValidationError):
            StatusArgs.model_validate({"app_id": "app-north-portal", "partner_id": "partner-west"})

    def test_not_found_reaches_the_model_as_one_error(self):
        def missing(args):
            raise AppNotFound("app app-west-console not found")

        text, status = execute(
            "get_app_status",
            '{"app_id": "app-west-console"}',
            {"get_app_status": missing},
            ARG_MODELS,
            lambda name, args: guard(name, args, "confirm", lambda n, a: False),
            sleep=lambda _s: None,
        )
        self.assertEqual(status, "error")
        self.assertEqual(text, "ERROR: AppNotFound: app app-west-console not found")

    def test_stdio_server_uses_partner_id_from_the_environment(self):
        asyncio.run(self._stdio())

    async def _stdio(self):
        async with Client(server_params("partner-north")) as client:
            listed = {tool.name: tool for tool in (await client.list_tools()).tools}
            self.assertTrue(listed["get_app_status"].annotations.read_only_hint)
            self.assertEqual(set(listed["get_app_status"].input_schema["properties"]), {"app_id"})

            own = await client.call_tool("get_app_status", {"app_id": "app-north-portal"})
            self.assertFalse(own.is_error)
            body = json.loads(_mcp_text(own))
            self.assertEqual(body, {"app_id": "app-north-portal", "name": "North Portal", "status": "active"})

            foreign = await client.call_tool("get_app_status", {"app_id": "app-west-console"})
            missing = await client.call_tool("get_app_status", {"app_id": "app-missing"})
            self.assertTrue(foreign.is_error and missing.is_error)
            self.assertIn("access denied", _mcp_text(foreign))
            self.assertIn("not found", _mcp_text(missing))
            self.assertNotIn("access denied", _mcp_text(missing))
            self.assertNotIn("West Console", _mcp_text(foreign))

            bypass = await client.call_tool(
                "get_app_status",
                {"app_id": "app-west-console", "partner_id": "partner-west"},
            )
            self.assertTrue(bypass.is_error)
            self.assertNotIn("West Console", _mcp_text(bypass))

            bad = await client.call_tool("get_app_status", {"app_id": "bad id"})
            self.assertTrue(bad.is_error)
            self.assertNotIn("North Portal", _mcp_text(bad))

        async with Client(server_params("")) as client:
            empty = await client.call_tool("get_app_status", {"app_id": "app-north-portal"})
            text = _mcp_text(empty)
            self.assertTrue(empty.is_error)
            self.assertIn("PARTNER_ID is not set", text)
            self.assertNotIn("North Portal", text)
            self.assertNotIn("West Console", text)

    def test_host_client_returns_the_row_and_raises_for_the_other_partner(self):
        client = AppStatusClient("partner-north", tool_timeout_s=5)
        client.start()
        try:
            own = client.get_app_status(StatusArgs(app_id="app-north-portal"))
            self.assertEqual(own["name"], "North Portal")
            with self.assertRaises(AppAccessDenied) as foreign:
                client.get_app_status(StatusArgs(app_id="app-west-console"))
            self.assertNotIn("West Console", str(foreign.exception))
            with self.assertRaises(AppNotFound):
                client.get_app_status(StatusArgs(app_id="app-missing"))
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()

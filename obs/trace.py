"""Request tracing: one JSON line per request, spans with durations, tokens and cost, one shared trace_id.

The shape follows OpenTelemetry (trace_id, span_id, parent_id, name, start offset, duration) so the file can be loaded
into a real tracing backend later. It is written by hand because the case allows it and because the file has to be
checked for PII: every line goes through guardrails.pii.mask_obj right before it is written.

Stages seen in a trace: guard_in, cache, retrieve (search + rerank), model, tool:<name>, guard_out.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from guardrails.pii import mask_obj


class Trace:
    def __init__(self, name: str, principal: str = "-", trace_id: str | None = None):
        self.trace_id = trace_id or uuid.uuid4().hex
        self.name = name
        self.principal = principal  # the key id, never the key
        self.started = time.perf_counter()
        self.started_at = time.time()
        self.spans: list[dict] = []
        self.attrs: dict = {}

    @contextmanager
    def span(self, name: str, **attrs) -> Iterator[dict]:
        """Time a block. The yielded dict collects attributes (tokens, cost, decision) set inside the block."""
        rec: dict = {"span_id": uuid.uuid4().hex[:16], "name": name, "start_ms": round((time.perf_counter() - self.started) * 1000, 1), **attrs}
        t0 = time.perf_counter()
        try:
            yield rec
        except Exception as e:  # the span records the failure kind, then the error continues up
            rec["error"] = type(e).__name__
            raise
        finally:
            rec["ms"] = round((time.perf_counter() - t0) * 1000, 1)
            self.spans.append(rec)

    def add(self, name: str, ms: float, **attrs) -> None:
        """Record a stage that was timed elsewhere (retriever timings, the agent loop's timeline)."""
        self.spans.append({"span_id": uuid.uuid4().hex[:16], "name": name, "start_ms": None, "ms": round(ms, 1), **attrs})

    def stage_ms(self) -> dict[str, float]:
        """Total milliseconds per stage name: what the benchmark reports instead of one number."""
        out: dict[str, float] = {}
        for s in self.spans:
            out[s["name"]] = round(out.get(s["name"], 0.0) + (s.get("ms") or 0.0), 1)
        return out

    def to_dict(self) -> dict:
        return {
            "trace_id": self.trace_id,
            "name": self.name,
            "principal": self.principal,
            "ts": self.started_at,
            "total_ms": round((time.perf_counter() - self.started) * 1000, 1),
            "spans": self.spans,
            **self.attrs,
        }


class TraceSink:
    """Appends masked trace lines to a file. A lock keeps lines whole when threads write at once."""

    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self.log = logging.getLogger("trace")

    def write(self, trace: Trace) -> dict:
        record = mask_obj(trace.to_dict())  # last line of defence: even a forgotten raw value is masked here
        line = json.dumps(record, ensure_ascii=False)
        if self.path:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
        self.log.info(line)
        return record

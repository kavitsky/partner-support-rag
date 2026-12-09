"""Remove documentation text from saved traces before they are written to a file that is committed.

Why: the repo does not redistribute the documentation text (README, "Corpus and storage policy"). A tool result from
search_docs holds full passages. A trace file that keeps them would put the corpus back into the repository through
the back door. Titles, sections, URLs and dates stay, so a reviewer can still see WHAT was retrieved.

Run once over the files that were committed before this rule existed:
    python -m evals.scrub results/agent
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def scrub_result(text: str) -> str:
    """Replace every "passage" value inside a search_docs result with the marker "<omitted>". Other text is unchanged."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return text
    for item in data["results"]:
        # An already scrubbed marker is left alone, so running this twice does not change a marker.
        if isinstance(item, dict) and isinstance(item.get("passage"), str) and not item["passage"].startswith("<omitted"):
            item["passage"] = "<omitted>"
    return json.dumps(data, ensure_ascii=False)


def scrub_record(record: dict) -> dict:
    """A copy of one eval record whose tool results carry no passage text. The input is not modified."""
    out = json.loads(json.dumps(record))
    for call in (out.get("trace") or {}).get("tool_calls", []):
        if isinstance(call.get("result"), str):
            call["result"] = scrub_result(call["result"])
    # A stopped run (budget, outage) shows the gathered tool results as "tool_name: {json}" lines in the answer.
    if isinstance(out.get("answer"), str):
        lines = []
        for line in out["answer"].split("\n"):
            head, sep, tail = line.partition(": ")
            lines.append(head + sep + scrub_result(tail) if sep and tail.startswith("{") else line)
        out["answer"] = "\n".join(lines)
    return out


def scrub_file(path: Path) -> int:
    """Rewrite one traces.jsonl in place. Returns how many records changed."""
    lines, changed = [], 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        new = scrub_record(rec)
        changed += new != rec
        lines.append(json.dumps(new, ensure_ascii=False))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return changed


if __name__ == "__main__":
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "results")
    for f in sorted(root.rglob("traces.jsonl")):
        print(f"{f}: {scrub_file(f)} records scrubbed")

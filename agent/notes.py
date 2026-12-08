"""Write one local note per idempotency key. A repeat of the key returns the first note."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from agent.schemas import NoteArgs


def derive_key(app_id: str, summary: str) -> str:
    """The idempotency key comes from the note itself, not from the model.

    A key the model chooses only protects against a duplicate if the model repeats the same key. After a
    dropped connection or a timeout, a model can easily invent a new one, and the note is written twice.
    Hashing the content means the same app and the same text always map to the same file.
    Case and extra whitespace in the summary are ignored, so "Rate limit" and "rate  limit" are one note.
    """
    canonical = app_id + "\n" + re.sub(r"\s+", " ", summary.lower()).strip()
    return hashlib.sha256(canonical.encode()).hexdigest()


def note_path(directory: Path, idempotency_key: str) -> Path:
    """Hash the key into the file name so the key cannot be used as a path."""
    root = directory.resolve()
    digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
    path = (root / f"{digest}.json").resolve()
    if path.parent != root:
        raise ValueError("note path escapes the notes directory")
    return path


def save_note(args: NoteArgs, directory: Path) -> dict:
    """Create the note, or return the one already stored for this content. The second call does not overwrite it."""
    directory.mkdir(parents=True, exist_ok=True)
    key = derive_key(args.app_id, args.summary)
    path = note_path(directory, key)
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        return {**existing, "created": False}
    payload = {
        "idempotency_key": key,
        "app_id": args.app_id,
        "summary": args.summary,
        "created": True,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload

"""Argument and result shapes. The model sees the argument schemas. The result schemas stay in code."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# A note's app id is a label, not a path. ✅ get_app_status uses this same pattern.
APP_ID = r"^[A-Za-z0-9_-]{1,64}$"


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchArgs(Args):
    query: str = Field(min_length=2, max_length=300)
    # There is no k field. "Read every page" cannot widen the search; code always asks for 5.
    doc_set: Literal["open_api", "booking_engine"] | None = None


class NoteArgs(Args):
    # No idempotency_key field. Code derives it from app_id + summary (agent/notes.py, derive_key),
    # so the model cannot create a duplicate by inventing a new key.
    app_id: str = Field(pattern=APP_ID)
    summary: str = Field(min_length=1, max_length=500)


class StatusArgs(Args):
    # No partner field. The server reads PARTNER_ID from its own environment.
    app_id: str = Field(pattern=APP_ID)


class SearchHit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sid: str
    title: str
    section: str
    url: str
    updated_at: str
    passage: str


class SearchOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    results: list[SearchHit]


class NoteOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str
    app_id: str
    summary: str
    created: bool


class StatusOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app_id: str
    name: str
    status: str


ARG_MODELS = {"search_docs": SearchArgs, "save_note": NoteArgs, "get_app_status": StatusArgs}
OUTPUT_MODELS = {"search_docs": SearchOutput, "save_note": NoteOutput, "get_app_status": StatusOutput}


def validate_output(name: str, payload: dict) -> dict:
    """Reject a renamed or missing field. The caller turns this into ERROR text, not a quiet empty answer."""
    return OUTPUT_MODELS[name].model_validate(payload).model_dump(mode="json")

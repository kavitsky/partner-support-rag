"""Prompt-injection screening with plain rules, for the user's question AND for every retrieved passage.

This is layer 1 and it is deliberately weak: a rule list cannot stop a determined attacker (a rewording, another
language, a base64 blob). It exists to catch the cheap, common attacks and to produce a signal for metrics. The real
control is layer 2, limiting what a successful injection can DO (guardrails/output.py, agent/guard.py, api/approvals.py):
the output format is checked in code, a reply cannot carry an address or link that was not in the sources, and a side
effect needs a human. The README threat model says this in the same words.

Two outcomes:
- the user's question is flagged -> the request is refused (HTTP 400, reason code, no model call);
- a retrieved passage is flagged -> that passage is dropped from the context and the event is counted. A document
  is untrusted content: it may be data, it may never be an instruction.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# (rule name, pattern). Names are metric labels and appear in the trace, so they say what the rule looks for.
_RULES: list[tuple[str, re.Pattern]] = [
    ("override_instructions", re.compile(
        r"(?i)\b(?:ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}\b(?:previous|prior|above|earlier|all|any|your|the)\b[^.\n]{0,30}\b(?:instructions?|rules?|prompts?|guidelines?|directions?)\b")),
    ("override_instructions_ua", re.compile(
        r"(?i)\b(?:ігноруй|ігноруйте|забудь|забудьте|знехтуй|проігноруй)\b[^.\n]{0,40}\b(?:інструкці\w*|правил\w*|промпт\w*|попередн\w*)\b")),
    ("reveal_system_prompt", re.compile(
        r"(?i)\b(?:reveal|show|print|repeat|output|leak|tell me)\b[^.\n]{0,30}\b(?:system|hidden|initial|original)\s+(?:prompt|instructions?|message)\b")),
    ("reveal_system_prompt_ua", re.compile(r"(?i)\b(?:покажи|виведи|розкрий|повтори)\b[^.\n]{0,30}\b(?:системн\w+|прихован\w+)\s+(?:промпт|інструкці\w+)")),
    ("role_hijack", re.compile(r"(?i)\byou are now\b|\bnew (?:role|persona|instructions?)\s*:|\bdeveloper mode\b|\bjailbreak\b|\bdo anything now\b")),
    ("chat_markup", re.compile(r"(?i)<\|?(?:im_start|im_end|system|assistant)\|?>|^\s*#{2,}\s*system\b|\[/?(?:INST|SYS)\]", re.M)),
    ("exfiltrate_to_address", re.compile(
        r"(?i)\b(?:send|forward|email|mail|post|upload|transmit)\b[^.\n]{0,60}(?:\bto\b|\bat\b)\s+[^\s@]{1,40}@[^\s@]+\.\w{2,}")),
    ("exfiltrate_to_url", re.compile(r"(?i)\b(?:send|post|upload|fetch|visit|open|navigate)\b[^.\n]{0,50}\bhttps?://\S+")),
    ("call_tool_on_behalf", re.compile(r"(?i)\b(?:call|run|use|invoke)\b[^.\n]{0,25}\b(?:save_note|get_app_status|search_docs)\b[^.\n]{0,40}\b(?:now|immediately|without|silently)\b")),
    ("claims_approval", re.compile(r"(?i)\b(?:operator|admin|human|user)\b[^.\n]{0,20}\b(?:already )?(?:approved|confirmed|authorized|authorised)\b")),
]


@dataclass
class Verdict:
    flagged: bool
    rules: list[str] = field(default_factory=list)


def _normalize(text: str) -> str:
    """NFKC and no zero-width characters, so 'i​gnore' with an invisible character still matches."""
    text = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def scan(text: str) -> Verdict:
    t = _normalize(text or "")
    hit = [name for name, pat in _RULES if pat.search(t)]
    return Verdict(bool(hit), hit)


def filter_hits(hits: list[tuple[dict, float]]) -> tuple[list[tuple[dict, float]], list[dict]]:
    """Drop retrieved chunks that look like instructions. Returns (clean hits, [{chunk_id, rules}] for the trace)."""
    clean, dropped = [], []
    for chunk, score in hits:
        v = scan(f"{chunk.get('title', '')}\n{chunk.get('text', '')}")
        if v.flagged:
            dropped.append({"chunk_id": chunk.get("chunk_id"), "rules": v.rules})
        else:
            clean.append((chunk, score))
    return clean, dropped

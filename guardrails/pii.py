"""PII detection and masking, with rules for Ukrainian data that ready-made libraries do not know.

Where it runs (api/pipeline.py): ONCE, at the door, before anything else. After that the model prompt, the cache key,
the logs, the trace and the job results only ever see masks like <PHONE_1>. Masking only "before the model" would
leave the raw value in the logs, which is the mistake the case warns about. A last pass in obs/trace.py masks
every line written to the trace file again, so a code path that forgets still cannot leak.

What it finds (each rule has a test in tests/guardrails/test_pii.py):
- UA phone numbers: +380 50 123 45 67, +38(050)123-45-67, 0501234567, 050-123-45-67, 380501234567
- ІПН / РНОКПП: 10 digits that pass the official checksum, or 10 digits right after the words ІПН, ИНН, РНОКПП, tax id
- bank cards (13-19 digits, Luhn check), UA IBAN, email, API keys and bearer tokens, UA passport (series + 6 digits)

What it does NOT find (stated in the README, not hidden): people's names, street addresses and any free text that
has no fixed shape. Catching those needs an NER model; that was left out on purpose (size, and weak Ukrainian support).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Lower number wins when two rules match overlapping text. A card must not be reported as a phone, and so on.
PRIORITY = {"SECRET": 0, "CARD": 1, "IBAN": 2, "IPN": 3, "PASSPORT": 4, "PHONE": 5, "EMAIL": 6}

_SEP = r"[\s\-.]?"
# One national number: 0XX XXX XX XX. The leading 38 / +38 / +380 form is optional. The area/operator code may be
# written in brackets, with or without the zero ("+380 (50) 123-45-67").
_PHONE = re.compile(
    rf"(?<!\d)(?:\+?38{_SEP})?\(?0\d{{2}}\)?{_SEP}\d{{3}}{_SEP}\d{{2}}{_SEP}\d{{2}}(?!\d)"
    rf"|(?<!\d)\+?380{_SEP}\(?\d{{2}}\)?{_SEP}\d{{3}}{_SEP}\d{{2}}{_SEP}\d{{2}}(?!\d)"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
_IBAN = re.compile(r"\bUA\d{2}[ ]?(?:[0-9A-Z]{4}[ ]?){5}[0-9A-Z]{1,5}\b")
_CARD = re.compile(r"(?<!\d)(?:\d[ \-]?){12,18}\d(?!\d)")
_TEN_DIGITS = re.compile(r"(?<!\d)\d{10}(?!\d)")
_IPN_WORD = re.compile(r"(?i)(?:іпн|ипн|інн|инн|рнокпп|tax\s*id|tin|ipn)\W{0,12}(\d{10})(?!\d)")
_PASSPORT = re.compile(r"\b[А-ЯІЇЄҐ]{2}\s?\d{6}\b")
_PASSPORT_WORD = re.compile(r"(?i)(?:паспорт|passport)\W{0,15}(\d{9})(?!\d)")
_SECRETS = [
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\b(?:api[_\- ]?key|secret|password|пароль|token)\s*[:=]\s*\S{6,}"),
]

_IPN_WEIGHTS = (-1, 5, 7, 9, 4, 6, 10, 5, 7)


def ipn_valid(digits: str) -> bool:
    """The official check digit of a Ukrainian tax number: weights -1 5 7 9 4 6 10 5 7, sum mod 11, mod 10.

    The check removes false positives: a random 10-digit order or reservation number passes it about 1 time in 10,
    and a typo in a real number almost never does (that is why the keyword rule exists as a second path).
    """
    if len(digits) != 10 or not digits.isdigit():
        return False
    total = sum(int(d) * w for d, w in zip(digits[:9], _IPN_WEIGHTS))
    return (total % 11) % 10 == int(digits[9])


def luhn_valid(digits: str) -> bool:
    if not 13 <= len(digits) <= 19 or not digits.isdigit():
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
    return total % 10 == 0


@dataclass
class PiiResult:
    text: str                                   # the masked text
    found: dict[str, int] = field(default_factory=dict)  # label -> how many distinct values were masked

    @property
    def has_pii(self) -> bool:
        return bool(self.found)


def _candidates(text: str) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    for pat in _SECRETS:
        out += [(m.start(), m.end(), "SECRET") for m in pat.finditer(text)]
    for m in _CARD.finditer(text):
        if luhn_valid(re.sub(r"\D", "", m.group())):
            out.append((m.start(), m.end(), "CARD"))
    out += [(m.start(), m.end(), "IBAN") for m in _IBAN.finditer(text)]
    for m in _TEN_DIGITS.finditer(text):
        if ipn_valid(m.group()):
            out.append((m.start(), m.end(), "IPN"))
    out += [(m.start(1), m.end(1), "IPN") for m in _IPN_WORD.finditer(text)]
    out += [(m.start(), m.end(), "PASSPORT") for m in _PASSPORT.finditer(text)]
    out += [(m.start(1), m.end(1), "PASSPORT") for m in _PASSPORT_WORD.finditer(text)]
    out += [(m.start(), m.end(), "PHONE") for m in _PHONE.finditer(text)]
    out += [(m.start(), m.end(), "EMAIL") for m in _EMAIL.finditer(text)]
    return out


def mask(text: str) -> PiiResult:
    """Replace every detected value with <LABEL_n>. The same value gets the same n inside one call."""
    if not text:
        return PiiResult(text or "")
    accepted: list[tuple[int, int, str]] = []
    for start, end, label in sorted(_candidates(text), key=lambda c: (PRIORITY[c[2]], c[0])):
        if all(end <= s or start >= e for s, e, _ in accepted):
            accepted.append((start, end, label))
    accepted.sort()
    seen: dict[tuple[str, str], int] = {}
    counts: dict[str, int] = {}
    parts, pos = [], 0
    for start, end, label in accepted:
        value = re.sub(r"[\s\-.()]", "", text[start:end]) if label in ("PHONE", "IPN", "CARD", "IBAN") else text[start:end]
        if label == "PHONE":
            value = re.sub(r"\D", "", value)[-9:]  # +380501234567 and 0501234567 are the same person: compare the national part
        key = (label, value.lower())
        if key not in seen:
            counts[label] = counts.get(label, 0) + 1
            seen[key] = counts[label]
        parts += [text[pos:start], f"<{label}_{seen[key]}>"]
        pos = end
    parts.append(text[pos:])
    return PiiResult("".join(parts), counts)


def mask_text(text: str) -> str:
    return mask(text).text


# Ids the code generates itself (uuid4().hex, sha256 hex). About 1 in 110 random trace ids holds a digit run that looks
# like a phone, a valid tax number or a card; masked, the id no longer matches the one the client got. An id is left
# alone only if its key is one of these AND the value is bare lowercase hex with at least one letter, so digits-only
# PII written into an id field by mistake is still masked.
ID_KEYS = frozenset({"trace_id", "span_id", "parent_id", "approval_id", "job_id", "idempotency_key"})
_GENERATED_ID = re.compile(r"(?=[0-9a-f]*[a-f])[0-9a-f]{16,64}")


def is_generated_id(value: str) -> bool:
    return bool(_GENERATED_ID.fullmatch(value))


def mask_obj(obj, _key: str | None = None):
    """Mask every string inside nested dicts and lists. Used on whole trace records before they are written."""
    if isinstance(obj, str):
        return obj if _key in ID_KEYS and is_generated_id(obj) else mask_text(obj)
    if isinstance(obj, dict):
        return {k: mask_obj(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [mask_obj(v) for v in obj]
    return obj

"""Mask PII in EVERY log record, whoever writes it.

The pipeline masks the question at the door, and the trace sink masks again before writing. This is the third net: a
LogRecord factory masks the message of any `logging` call anywhere (a library, an exception message, a debug line added
later) the moment the record is created, so no handler, formatter or file can ever see the raw value.
A logger or handler filter would not be enough: filters belong to one logger or handler, and uvicorn adds its own handlers
after the app starts. The record factory is process-wide.

Masking only "before the model" would leave raw values in the logs; this is the part that closes that gap.
"""

from __future__ import annotations

import logging

from guardrails.pii import is_generated_id, mask_text

_original_factory = logging.getLogRecordFactory()
_installed = False
# obs/trace.py TraceSink logs each trace line after mask_obj has masked it field by field. Masking the JSON again as
# free text would rewrite digit runs inside trace ids and timestamps as fake phones or tax numbers.
_PREMASKED_LOGGERS = frozenset({"trace"})


def _mask_arg(value: str) -> str:
    return value if is_generated_id(value) else mask_text(value)


def _masking_factory(*args, **kwargs) -> logging.LogRecord:
    record = _original_factory(*args, **kwargs)
    if record.name in _PREMASKED_LOGGERS:
        return record
    try:
        # Mask the format string AND every string argument, but keep `args` a tuple/dict: other formatters (uvicorn's
        # access log) unpack record.args and break if it is replaced. A value split across two args is not caught;
        # the pipeline masks the question before it can reach a log call, so this is the safety net, not the first line.
        if isinstance(record.msg, str):
            record.msg = mask_text(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_mask_arg(a) if isinstance(a, str) else a for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _mask_arg(v) if isinstance(v, str) else v for k, v in record.args.items()}
        if record.exc_info and record.exc_info[1] is not None:
            record.exc_text = mask_text(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None  # the handler would format the raw traceback again
    except Exception:  # logging must never break the request
        pass
    return record


def install_masking() -> None:
    global _installed
    if not _installed:
        logging.setLogRecordFactory(_masking_factory)
        _installed = True

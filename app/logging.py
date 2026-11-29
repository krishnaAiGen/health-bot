"""structlog JSON logging with PII redaction (PRD section 10: hashed ids, masked phones)."""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import MutableMapping
from typing import Any

import structlog

from app.config import get_settings

PHONE_RE = re.compile(r"\+?\d[\d\s-]{8,14}\d")
HASHED_KEYS = frozenset({"patient_id", "acting_for_id", "thread_id", "booked_by"})
PHONE_KEYS = frozenset({"phone", "from", "to", "wa_from", "wa_to", "display_number"})


def hash_identifier(value: object) -> str:
    return "h:" + hashlib.sha256(str(value).encode()).hexdigest()[:16]


def mask_phone(value: str) -> str:
    """Keep country code hint and last 2 digits: +9198******01."""
    digits = re.sub(r"\D", "", value)
    if len(digits) < 6:
        return "***"
    return f"+{digits[:4]}{'*' * (len(digits) - 6)}{digits[-2:]}"


def redact_pii(
    _logger: logging.Logger, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    for key, value in list(event_dict.items()):
        if value is None:
            continue
        if key in HASHED_KEYS:
            event_dict[key] = hash_identifier(value)
        elif key in PHONE_KEYS and isinstance(value, str):
            event_dict[key] = mask_phone(value)
        elif isinstance(value, str) and key in ("event", "exception"):
            event_dict[key] = PHONE_RE.sub(lambda m: mask_phone(m.group(0)), value)
    return event_dict


def configure_logging() -> None:
    settings = get_settings()
    renderer: structlog.types.Processor = (
        structlog.dev.ConsoleRenderer() if settings.is_dev else structlog.processors.JSONRenderer()
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            redact_pii,  # after format_exc_info so tracebacks are redacted too
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        cache_logger_on_first_use=True,
    )

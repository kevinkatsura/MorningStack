"""Structured JSON logging with contextvars trace propagation."""

from __future__ import annotations

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

_worker_trace_id: ContextVar[str | None] = ContextVar("worker_trace_id", default=None)
_candidate_trace_id: ContextVar[str | None] = ContextVar(
    "candidate_trace_id", default=None
)


def set_worker_trace_id(trace_id: str | None) -> None:
    """Bind worker_trace_id for the current execution context."""
    _worker_trace_id.set(trace_id)


def set_candidate_trace_id(trace_id: str | None) -> None:
    """Bind candidate_trace_id for the current candidate attempt."""
    _candidate_trace_id.set(trace_id)


def get_logger(name: str = "morningstack") -> logging.Logger:
    """Return a configured stdout logger without duplicating handlers."""
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def log_event(
    logger: logging.Logger,
    level: str,
    event: str,
    **fields: Any,
) -> None:
    """Emit a single-line structured JSON log event."""
    payload: dict[str, Any] = {
        "timestamp_utc": datetime.now(UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "level": level.upper(),
        "event": event,
    }

    worker_id = _worker_trace_id.get()
    if worker_id:
        payload["worker_trace_id"] = worker_id

    candidate_id = _candidate_trace_id.get()
    if candidate_id:
        payload["candidate_trace_id"] = candidate_id

    for key, value in fields.items():
        if value is not None:
            payload[key] = value

    log_fn = getattr(logger, level.lower(), logger.info)
    log_fn(json.dumps(payload, ensure_ascii=False, default=str))

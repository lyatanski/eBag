"""Logging to stderr: one JSON object per line (or plain text for local use).

Every record carries the trace ID of the request it was logged in, which is also the request
ID returned to the client in ``X-Request-ID``, so one value finds a request's log lines, its
trace and the client's report.
"""

import json
import logging
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Literal

from opentelemetry import trace

# Set by the request middleware for the duration of each request.
trace_id_var: ContextVar[str | None] = ContextVar("trace_id", default=None)

# Attributes every LogRecord has; anything else on a record came from ``extra=`` and is
# written as a field of its own.
_STANDARD_ATTRIBUTES = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
    "trace_id",
    "span_id",
    "color_message",  # uvicorn's copy of the message with terminal colour codes
}


class TraceContextFilter(logging.Filter):
    """Adds ``trace_id`` (the request's) and ``span_id`` (when tracing is on) to records."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.trace_id = trace_id_var.get()
        span = trace.get_current_span().get_span_context()
        record.span_id = trace.format_span_id(span.span_id) if span.is_valid else None
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in ("trace_id", "span_id"):
            if value := getattr(record, key, None):
                entry[key] = value
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRIBUTES and not key.startswith("_"):
                entry[key] = value
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            entry["stack"] = self.formatStack(record.stack_info)
        return json.dumps(entry, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s [%(trace_id)s] %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        if getattr(record, "trace_id", None) is None:
            record.trace_id = "-"
        return super().format(record)


class _ServiceHandler(logging.StreamHandler):
    """Marks the handler installed here, so configuring again replaces it."""


def configure_logging(level: str, log_format: Literal["json", "text"]) -> None:
    handler = _ServiceHandler()  # stderr
    handler.addFilter(TraceContextFilter())
    handler.setFormatter(JsonFormatter() if log_format == "json" else TextFormatter())

    # On the root logger, so libraries (uvicorn, SQLAlchemy, OpenTelemetry) log in the same
    # format. Their own levels still apply; the root stays at WARNING.
    root = logging.getLogger()
    for existing in [h for h in root.handlers if isinstance(h, _ServiceHandler)]:
        root.removeHandler(existing)
    root.addHandler(handler)
    logging.getLogger("app").setLevel(level)

    # Uvicorn configures its loggers before importing the app; send them through the handler
    # above instead. Its access log is replaced by the app's own (logger "app.access").
    for name in ("uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False

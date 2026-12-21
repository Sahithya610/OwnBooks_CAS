"""Safe JSON logging setup for OwnBooks application events."""

import json
import logging
import math
import os
from datetime import datetime, timezone


_STRUCTURED_HANDLER_MARKER = "_ownbooks_structured_handler"
_SAFE_FIELDS = (
    "event",
    "job_id",
    "duration_seconds",
    "total_reports",
    "successful_reports",
    "failed_reports",
    "in_progress_reports",
    "duplicate_reports",
    "total_holdings_processed",
    "holdings_processed",
    "transactions_processed",
    "matched_holdings",
    "unmatched_holdings",
    "trigger",
    "daily_time",
    "timezone",
    "dependency",
    "status",
    "http_status",
    "error_code",
)


class SafeStructuredFormatter(logging.Formatter):
    """Emit only fixed metadata and explicitly allowlisted numeric/status fields."""

    def format(self, record):
        payload = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
        }
        event = getattr(record, "event", None)
        payload["event"] = event if isinstance(event, str) else "application_event"

        for field in _SAFE_FIELDS:
            if field == "event" or not hasattr(record, field):
                continue
            value = getattr(record, field)
            if isinstance(value, float) and not math.isfinite(value):
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                payload[field] = value
        return json.dumps(payload, separators=(",", ":"), allow_nan=False)


def configure_logging(level=None):
    """Configure one safe structured root handler; repeated calls are idempotent."""
    configured_level = (level or os.getenv("LOG_LEVEL", "INFO")).strip().upper()
    numeric_level = getattr(logging, configured_level, None)
    if not isinstance(numeric_level, int):
        raise ValueError("LOG_LEVEL must be a valid Python logging level")

    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)
    handler = next(
        (
            existing
            for existing in root_logger.handlers
            if getattr(existing, _STRUCTURED_HANDLER_MARKER, False)
        ),
        None,
    )
    if handler is None:
        handler = logging.StreamHandler()
        setattr(handler, _STRUCTURED_HANDLER_MARKER, True)
        handler.setFormatter(SafeStructuredFormatter())
        root_logger.addHandler(handler)
    else:
        handler.setFormatter(SafeStructuredFormatter())
    return handler

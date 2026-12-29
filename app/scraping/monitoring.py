"""Best-effort recovery events. Only fixed fields and controlled values leave here."""

import json
import logging
import re
from contextvars import ContextVar
from threading import Lock
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from hashlib import sha256
from uuid import UUID

from sqlalchemy import event

from app.scraping.monitoring_schemas import Activity


logger = logging.getLogger("scraping.recovery")


def worker_label(value: str | None) -> str | None:
    return sha256(value.encode()).hexdigest()[:16] if value else None


def after_commit(session, notice: "RecoveryEvent", level: int = logging.INFO) -> None:
    """A diagnostic listener must never prevent an application transaction."""
    try:
        event.listen(session, "after_commit", lambda _: notice.emit(level=level), once=True)
    except Exception:
        pass


class ProcessEvents:
    """Bound to one scheduler lifecycle, including its executor callbacks."""

    def __init__(self, scheduler_id: UUID):
        self.scheduler_id = scheduler_id
        self.activity = Activity()
        self.lock = Lock()

    def record(self, item: "RecoveryEvent") -> None:
        field = {"success": "successful", "failed": "failed", "stale_write": "stale_writes",
                 "job_recovered": "recovered", "circuit_opened": "circuit_activations"}.get(item.outcome)
        if item.outcome in {"claimed", "probe_started"} and (item.attempt_number or 0) > 1:
            field = "job_retries"
        if item.outcome in {"lease_recovery_failed", "expiration_failed", "suspension_scan_failed",
                            "retry_scan_failed"}:
            field = "recovery_errors"
        with self.lock:
            if field:
                setattr(self.activity, field, getattr(self.activity, field) + 1)
                if field == "recovery_errors":
                    self.activity.last_recovery_error_at = datetime.now(timezone.utc)
            if item.outcome == "lease_expired" or (
                item.outcome in {"failed", "retry_scheduled"} and item.failure_category in
                {"WORKER_INTERRUPTED", "DEPLOYMENT_SHUTDOWN"} and not item.expired
            ):
                self.activity.interruptions += 1


process_events: ContextVar[ProcessEvents | None] = ContextVar("scraping_events", default=None)
execution: ContextVar[tuple | None] = ContextVar("scraping_execution", default=None)


@dataclass(frozen=True)
class RecoveryEvent:
    outcome: str
    run_id: UUID | None = None
    target_id: UUID | None = None
    worker_id: str | None = None
    attempt_number: int | None = None
    failure_category: str | None = None
    retry_decision: str | None = None
    next_retry_at: datetime | None = None
    lease_expires_at: datetime | None = None
    pending_age_seconds: float | None = None
    queue_wait_seconds: float | None = None
    consecutive_failures: int | None = None
    execution_origin: str | None = None
    status: str | None = None
    domain: str | None = None
    response_code: int | None = None
    expired: bool = False
    scheduled_at: datetime | None = None
    created_runs: int | None = None

    def emit(self, *, level: int = logging.INFO) -> None:
        try:
            if level == logging.DEBUG and not logger.isEnabledFor(logging.DEBUG):
                return
            fields = asdict(self)
            process = process_events.get()
            if process:
                process.record(self)
                fields["scheduler_id"] = process.scheduler_id
            context = execution.get()
            if context:
                for name, value in zip(("run_id", "target_id", "worker_id", "domain"), context):
                    if fields[name] is None:
                        fields[name] = value
            fields["scrape_run_id"] = fields["run_id"]
            fields["worker_id"] = worker_label(fields["worker_id"])
            if fields["domain"] and not re.fullmatch(r"[a-zA-Z0-9.:-]{1,255}", fields["domain"]):
                fields["domain"] = "redacted"
            for key in ("failure_category", "outcome", "retry_decision", "execution_origin", "status"):
                value = fields[key]
                if value is not None and not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", value):
                    fields[key] = "redacted"
            log = logger.info if level == logging.INFO else logger.debug if level == logging.DEBUG else logger.warning
            log("%s", json.dumps({k: v for k, v in fields.items() if v is not None}, default=str))
        except Exception:
            pass  # A broken log sink must never fail a collection.


def on_commit(session, run, outcome, *, decision=None, count=None, expired=False, level=logging.INFO):
    """Capture before lease release, publish only on successful transaction exit."""
    try:
        snapshot = RecoveryEvent(
            outcome, run.id, run.target_id, run.worker_id, run.retry_count + 1,
            run.failure_category, decision, run.next_retry_at, run.lease_expires_at,
            consecutive_failures=count, execution_origin=run.execution_origin,
            status=run.status, response_code=run.response_code, expired=expired,
        )
        after_commit(session, snapshot, level)
    except Exception:
        pass

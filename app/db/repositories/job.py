"""Persistent job lifecycle, idempotency, claiming, and recovery operations."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from time import sleep
from typing import Literal
from uuid import UUID

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, joinedload

from app.db.models import Job


@dataclass(frozen=True)
class IdempotentJobResult:
    job: Job
    created: bool

    @property
    def already_completed(self) -> bool:
        return self.job.status == "COMPLETED"


@dataclass(frozen=True)
class JobClaimResult:
    job: Job | None
    claimed: bool
    reason: Literal[
        "claimed", "not_found", "completed", "already_running",
        "result_exists", "not_claimable",
    ]


@dataclass(frozen=True)
class JobFinishResult:
    job: Job | None
    finished: bool
    reason: Literal["finished", "not_found", "ownership_lost"]


_UNSET = object()
_SQLITE_CREATE_RETRIES = 3


class JobRepository:
    """Repository operations never commit the caller's SQLAlchemy session."""

    def __init__(self, session: Session):
        self.session = session

    def create(self, report_id: UUID, **values) -> Job:
        job = Job(report_id=report_id, **values)
        self.session.add(job)
        self.session.flush()
        return job

    def get_by_id(self, job_id: UUID) -> Job | None:
        statement = (
            select(Job)
            .options(joinedload(Job.result))
            .where(Job.id == job_id)
        )
        return self.session.scalars(statement).unique().one_or_none()

    def get_by_idempotency_key(self, idempotency_key: str) -> Job | None:
        statement = select(Job).where(Job.idempotency_key == idempotency_key)
        return self.session.scalars(statement).one_or_none()

    def create_idempotent(
        self,
        report_id: UUID,
        idempotency_key: str,
        **values,
    ) -> IdempotentJobResult:
        """Return an existing logical job or insert one under a unique key.

        The unique database constraint, rather than the initial lookup, settles
        concurrent create races. A savepoint keeps a duplicate-key error from
        invalidating a caller-owned transaction.
        """
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("idempotency_key must be a nonempty string")
        idempotency_key = idempotency_key.strip()

        existing = self.get_by_idempotency_key(idempotency_key)
        if existing is not None:
            return IdempotentJobResult(existing, created=False)

        values.setdefault("status", "PENDING")
        for attempt in range(_SQLITE_CREATE_RETRIES):
            try:
                with self.session.begin_nested():
                    job = Job(
                        report_id=report_id,
                        idempotency_key=idempotency_key,
                        **values,
                    )
                    self.session.add(job)
                    self.session.flush()
                return IdempotentJobResult(job, created=True)
            except IntegrityError:
                # The savepoint has rolled back; the outer transaction remains
                # usable. A competing insert can now be read at READ COMMITTED.
                existing = self.get_by_idempotency_key(idempotency_key)
                if existing is None:
                    raise
                return IdempotentJobResult(existing, created=False)
            except OperationalError as exc:
                if not self._is_retryable_sqlite_lock(exc):
                    raise
                existing = self.get_by_idempotency_key(idempotency_key)
                if existing is not None:
                    return IdempotentJobResult(existing, created=False)
                if attempt + 1 == _SQLITE_CREATE_RETRIES:
                    raise
                # Bounded backoff lets the competing SQLite writer finish;
                # the nested transaction has been rolled back by its context.
                sleep(0.025 * (attempt + 1))
        raise RuntimeError("unreachable idempotent job creation retry state")

    def _is_retryable_sqlite_lock(self, error: OperationalError) -> bool:
        if self.session.get_bind().dialect.name != "sqlite":
            return False
        message = str(error.orig).casefold()
        return "locked" in message or "database is busy" in message

    def update_status(
        self,
        job: Job,
        *,
        status: str,
        attempts: int | None = None,
        error_code=_UNSET,
        error_message=_UNSET,
        started_at: datetime | None = None,
        items_total: int | None = None,
        items_processed: int | None = None,
        items_failed: int | None = None,
        clear_errors: bool = False,
    ) -> Job:
        if status in {"RUNNING", "COMPLETED", "PARTIAL", "FAILED"}:
            raise ValueError("Use claim() and finish() for owned job lifecycle transitions")
        # This method is only for edits to jobs that have not entered the
        # worker lifecycle. In particular, retries must go through claim(),
        # which increments the claim generation and attempt count atomically.
        # Check the persisted status in the UPDATE predicate as well as the
        # supplied ORM object: another session may have claimed or completed
        # this job since the object was loaded.
        if status not in {"PENDING", "QUEUED"}:
            raise ValueError("update_status() only supports PENDING or QUEUED jobs")

        values = {"status": status}
        if attempts is not None:
            values["attempts"] = attempts
        if clear_errors:
            values.update(error_code=None, error_message=None)
        else:
            if error_code is not _UNSET:
                values["error_code"] = error_code
            if error_message is not _UNSET:
                values["error_message"] = error_message
        if started_at is not None:
            values["started_at"] = started_at
        if items_total is not None:
            values["items_total"] = items_total
        if items_processed is not None:
            values["items_processed"] = items_processed
        if items_failed is not None:
            values["items_failed"] = items_failed

        result = self.session.execute(
            update(Job)
            .where(
                Job.id == job.id,
                Job.status.in_(("PENDING", "QUEUED")),
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise ValueError(
                "update_status() cannot change a job after it leaves PENDING or QUEUED; "
                "use claim() and finish() for worker lifecycle transitions"
            )

        self.session.flush()
        refreshed = self.session.scalars(
            select(Job)
            .where(Job.id == job.id)
            .execution_options(populate_existing=True)
        ).one()
        return refreshed

    def claim(self, job_id: UUID, *, now: datetime | None = None) -> JobClaimResult:
        """Atomically transition one eligible job to RUNNING.

        PostgreSQL serializes concurrent updates on the target row. SQLite
        serializes writers and reevaluates the conditional update after the
        writer lock is acquired. The worker should commit this claim before
        starting work so another worker observes the RUNNING state promptly.
        """
        now = now or datetime.now(timezone.utc)
        claimable = ("PENDING", "QUEUED", "FAILED")
        statement = (
            update(Job)
            .where(
                Job.id == job_id,
                Job.status.in_(claimable),
                ~Job.result.has(),
            )
            .values(
                status="RUNNING",
                started_at=now,
                heartbeat_at=now,
                finished_at=None,
                duration_seconds=None,
                items_total=0,
                items_processed=0,
                items_failed=0,
                attempts=Job.attempts + 1,
                claim_generation=Job.claim_generation + 1,
            )
            .execution_options(synchronize_session=False)
        )
        result = self.session.execute(statement)
        self.session.flush()
        job = self.session.scalars(
            select(Job)
            .options(joinedload(Job.result))
            .where(Job.id == job_id)
            .execution_options(populate_existing=True)
        ).unique().one_or_none()

        if job is None:
            return JobClaimResult(None, False, "not_found")
        if result.rowcount == 1:
            return JobClaimResult(job, True, "claimed")
        if job.status == "COMPLETED":
            reason = "completed"
        elif job.status == "RUNNING":
            reason = "already_running"
        elif job.result is not None:
            reason = "result_exists"
        else:
            reason = "not_claimable"
        return JobClaimResult(job, False, reason)

    def touch_heartbeat(
        self,
        job_id: UUID,
        claim_generation: int,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Refresh activity only for the current RUNNING owner generation."""
        now = now or datetime.now(timezone.utc)
        result = self.session.execute(
            update(Job)
            .where(
                Job.id == job_id,
                Job.status == "RUNNING",
                Job.claim_generation == claim_generation,
            )
            .values(heartbeat_at=now)
            .execution_options(synchronize_session=False)
        )
        self.session.flush()
        return result.rowcount == 1

    def finish(
        self,
        job_id: UUID,
        claim_generation: int,
        *,
        status: Literal["COMPLETED", "PARTIAL", "FAILED"],
        items_total: int | None = None,
        items_processed: int | None = None,
        items_failed: int | None = None,
        error_code=_UNSET,
        error_message=_UNSET,
        clear_errors: bool = False,
        now: datetime | None = None,
    ) -> JobFinishResult:
        """Atomically finish a job only if the caller still owns its claim."""
        if status not in {"COMPLETED", "PARTIAL", "FAILED"}:
            raise ValueError("finish status must be COMPLETED, PARTIAL, or FAILED")
        now = now or datetime.now(timezone.utc)
        job = self.session.scalars(
            select(Job)
            .where(Job.id == job_id)
            .execution_options(populate_existing=True)
        ).one_or_none()
        if job is None:
            return JobFinishResult(None, False, "not_found")

        started_at = job.started_at
        if started_at is None:
            duration = Decimal("0.000")
        else:
            if started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            elapsed = max((now - started_at).total_seconds(), 0.0)
            duration = Decimal(str(elapsed)).quantize(Decimal("0.001"))

        values = {
            "status": status,
            "finished_at": now,
            "duration_seconds": duration,
        }
        if items_total is not None:
            values["items_total"] = items_total
        if items_processed is not None:
            values["items_processed"] = items_processed
        if items_failed is not None:
            values["items_failed"] = items_failed
        if clear_errors:
            values.update(error_code=None, error_message=None)
        else:
            if error_code is not _UNSET:
                values["error_code"] = error_code
            if error_message is not _UNSET:
                values["error_message"] = error_message

        result = self.session.execute(
            update(Job)
            .where(
                Job.id == job_id,
                Job.status == "RUNNING",
                Job.claim_generation == claim_generation,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        self.session.flush()
        updated = self.session.scalars(
            select(Job)
            .options(joinedload(Job.result))
            .where(Job.id == job_id)
            .execution_options(populate_existing=True)
        ).unique().one_or_none()
        if result.rowcount != 1:
            return JobFinishResult(updated, False, "ownership_lost")
        return JobFinishResult(updated, True, "finished")

    def recover_stale_running(
        self,
        stale_after: timedelta,
        *,
        now: datetime | None = None,
    ) -> int:
        """Mark stale RUNNING jobs FAILED so a later claim can retry them.

        Recovery is conditional on both RUNNING status and an old start time.
        Recovery metadata increments atomically. Existing error information is
        retained; recovery details fill only missing error fields.
        """
        if stale_after <= timedelta(0):
            raise ValueError("stale_after must be greater than zero")
        now = now or datetime.now(timezone.utc)
        cutoff = now - stale_after
        statement = (
            update(Job)
            .where(
                Job.status == "RUNNING",
                Job.started_at.is_not(None),
                func.coalesce(Job.heartbeat_at, Job.started_at) <= cutoff,
            )
            .values(
                status="FAILED",
                finished_at=now,
                recovery_count=Job.recovery_count + 1,
                last_recovered_at=now,
                error_code=case(
                    (Job.error_code.is_(None), "STALE_JOB_RECOVERED"),
                    else_=Job.error_code,
                ),
                error_message=case(
                    (Job.error_message.is_(None), "RUNNING job exceeded stale timeout"),
                    else_=Job.error_message,
                ),
            )
            .execution_options(synchronize_session=False)
        )
        result = self.session.execute(statement)
        self.session.flush()
        # Bulk updates bypass the identity map; expire cached Job rows so any
        # subsequent repository read observes the recovered database state.
        self.session.expire_all()
        return max(result.rowcount or 0, 0)

"""Transactional storage for scrape attempts and their validated observations."""

import logging
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Context, Decimal, Inexact, InvalidOperation
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.scraping.db import get_scraping_database
from app.scraping.adapters.base import ExtractionResult, NAVResult
from app.scraping.models import FundObservation, NAVObservation, ScrapeRun, ScrapeTarget
from app.scraping.retry_policy import Category, Failure, JobRetryPolicy, interruption
from app.scraping.schedule_config import DEFAULT_SCHEDULE, ScheduleConfig
from app.scraping.monitoring import RecoveryEvent, on_commit


@dataclass(frozen=True)
class CircuitPolicy:
    threshold: int = 5
    initial: timedelta = timedelta(hours=1)
    maximum: timedelta = timedelta(days=1)
    probe_limit: int = 1

    def __post_init__(self):
        if (any(type(n) is not int or n < 1 for n in (self.threshold, self.probe_limit))
                or not timedelta(0) < self.initial <= self.maximum):
            raise ValueError("Invalid circuit settings")


_SITE_FAILURES = {
    Category.TIMEOUT, Category.NETWORK, Category.DNS, Category.TLS, Category.COOLDOWN,
    Category.SERVER, Category.HTTP, Category.UNSAFE, Category.CONTENT, Category.SIZE,
    Category.INVALID, Category.EMPTY,
}


@dataclass(frozen=True)
class RunClaim:
    target: ScrapeTarget
    token: UUID


def _utc(value: datetime) -> datetime:
    # SQLite test sessions return naive UTC values for timezone-aware columns.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _now(session: Session) -> datetime:
    # PostgreSQL now() would freeze at transaction start, even across lock waits.
    clock = func.clock_timestamp() if session.get_bind().dialect.name == "postgresql" else func.current_timestamp()
    return _utc(session.scalar(select(clock)))


def _release(run: ScrapeRun) -> None:
    run.lease_token = run.worker_id = None
    run.lease_expires_at = run.last_heartbeat_at = None


class RunStateError(ValueError):
    """An attempt cannot enter the requested state from its current state."""


class CommitOutcomeUnknown(RuntimeError):
    """The database did not confirm whether the transaction committed."""


def _storage_units(value: Decimal) -> Decimal:
    """Require exact NUMERIC(20,6) representation, allowing trailing zeros."""
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError("Closing units must be a finite nonnegative Decimal")
    # Inexact traps discarded nonzero digits. InvalidOperation traps overflow
    # beyond 20 digits at scale six, independent of the caller's decimal context.
    context = Context(prec=20, traps=[Inexact, InvalidOperation])
    try:
        return value.quantize(Decimal("0.000001"), context=context)
    except (Inexact, InvalidOperation) as exc:
        raise ValueError("Closing units must fit NUMERIC(20,6) exactly") from exc


class ScrapePersistence:
    """Own one fresh session and transaction per operation.

    The factory must return a new session, never a caller-owned transaction.
    Creation and start survive later failures. A failed completion transaction
    rolls back entirely, leaving the worker free to call record_failure separately.
    No transaction needs to remain open during fetching or extraction.
    """

    def __init__(
        self, session_factory: Callable[[], Session] | None = None, *,
        policy: JobRetryPolicy = JobRetryPolicy(), lease_seconds: int = 120,
        circuit: CircuitPolicy = CircuitPolicy(),
        finalization_seconds: int = 300, batch_size: int = 500,
        schedule: ScheduleConfig | None = None,
    ) -> None:
        if type(lease_seconds) is not int or lease_seconds < 1:
            raise ValueError("Expected positive lease duration")
        self._session_factory = session_factory if session_factory is not None else get_scraping_database().sessions

        self.lease_seconds = lease_seconds
        self.policy = policy
        self.circuit = circuit
        if any(type(n) is not int or n <= 0 for n in (finalization_seconds, batch_size)):
            raise ValueError("Invalid finalization budget or batch size")
        self.finalization_seconds = finalization_seconds
        self.batch_size = batch_size
        self._schedule = schedule
        # Only the explicit offline SQLite sessionmaker may run a scheduler
        # without a PostgreSQL owner. Standalone persistence calls are unchanged.
        bind = getattr(self._session_factory, "kw", {}).get("bind")
        self.requires_scheduler_guard = getattr(getattr(bind, "dialect", None), "name", None) != "sqlite"

    @contextmanager
    def _admission_transaction(self, bound: Session | None) -> Iterator[Session]:
        """A guarded transaction belongs to the guard. Standalone calls own theirs."""
        if bound is not None:
            if not bound.in_transaction():
                raise RuntimeError("Expected an active scheduler transaction")
            yield bound
        else:
            with self._session_factory() as session, session.begin():
                yield session

    def bind_schedule(self, config: ScheduleConfig) -> None:
        """Bind once at scheduler construction, before any concurrent claims."""
        if self._schedule is not None and any(
            getattr(self._schedule, key) != getattr(config, key)
            for key in ("timezone", "start", "end", "max_catch_up_minutes")
        ):
            raise ValueError("Persistence is already bound to a different collection window")
        self._schedule = config

    @property
    def schedule(self) -> ScheduleConfig:
        return self._schedule or DEFAULT_SCHEDULE

    def uses_factory(self, factory: Callable[[], Session]) -> bool:
        return self._session_factory is factory

    def _terminal_failure(self, session: Session, run: ScrapeRun, target: ScrapeTarget,
                          now: datetime) -> None:
        """Caller holds the target lock. Only provider/response failures count."""
        if run.failure_category not in _SITE_FAILURES:
            return
        target.last_failure_at = now
        target.last_failure_category = run.failure_category
        target.consecutive_failures += 1
        count = target.consecutive_failures
        if count >= self.circuit.threshold:
            delay = self.circuit.initial
            for _ in range(count - self.circuit.threshold):
                if delay >= self.circuit.maximum - delay:
                    delay = self.circuit.maximum
                    break
                delay *= 2
            target.suspended_until = now + delay
            on_commit(session, run, "circuit_opened", count=count)
        elif count > 1:
            on_commit(session, run, "repeated_failure", count=count)

    def create_run(self, target_id: UUID, scheduled_at: datetime) -> UUID:
        """Create a PENDING attempt. The database enforces one run per target slot."""
        if scheduled_at.utcoffset() is None:
            raise ValueError("Scheduled time must be timezone-aware")
        with self._session_factory() as session, session.begin():
            if session.get(ScrapeTarget, target_id) is None:
                raise LookupError("Scrape target not found")
            run = ScrapeRun(target_id=target_id, scheduled_at=scheduled_at, execution_origin="MANUAL")
            session.add(run)
            session.flush()
            on_commit(session, run, "manual_created")
            return run.id

    @staticmethod
    def _lock_run(
        session: Session, run_id: UUID, token: UUID | None = None, *, renewal=False,
    ) -> ScrapeRun:
        """Serialize state changes and prevent overwriting a completed attempt."""
        run = session.get(ScrapeRun, run_id, with_for_update=True)
        if run is None:
            raise LookupError("Scrape run not found")
        if run.status not in {"PENDING", "RUNNING"}:
            if token is not None and not renewal:
                RecoveryEvent("stale_write", run_id, run.target_id).emit()
            raise RunStateError(f"Cannot modify a {run.status} run")
        if token is None:
            if run.execution_origin != "MANUAL":
                raise RunStateError("Scheduled attempt requires ownership")
        elif (run.execution_origin != "SCHEDULED" or run.status != "RUNNING" or run.lease_token != token
              or run.lease_expires_at is None or _utc(run.lease_expires_at) <= _now(session)):
            if not renewal:
                RecoveryEvent("stale_write", run_id, run.target_id).emit()
            raise RunStateError("Attempt ownership lost")
        return run

    def start_run(self, run_id: UUID) -> None:
        """Mark a pending run as running before external work begins."""
        with self._session_factory() as session, session.begin():
            run = self._lock_run(session, run_id)
            if run.status != "PENDING":
                raise RunStateError("Run already started")
            run.status = "RUNNING"
            run.started_at = _now(session)

    def prepare_slot(self, scheduled_at: datetime, *, _session: Session | None = None) -> int:
        """Durably enqueue active targets that existed at this slot, ignoring only slot conflicts."""
        if scheduled_at.utcoffset() is None:
            raise ValueError("Scheduled time must be timezone-aware")
        slot = scheduled_at.astimezone(timezone.utc)
        with self._admission_transaction(_session) as session:
            dialect = session.get_bind().dialect.name
            insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}[dialect]
            targets = session.scalars(
                select(ScrapeTarget.id)
                .where(ScrapeTarget.is_active.is_(True), ScrapeTarget.created_at <= slot)
                .order_by(ScrapeTarget.id)
            ).all()
            created = 0
            for start in range(0, len(targets), 250):
                values = [
                    {"target_id": target_id, "scheduled_at": slot, "status": "PENDING",
                     "execution_origin": "SCHEDULED"}
                    for target_id in targets[start:start + 250]
                ]
                statement = insert(ScrapeRun).values(values).on_conflict_do_nothing(
                    index_elements=[ScrapeRun.target_id, ScrapeRun.scheduled_at],
                ).returning(ScrapeRun.id)
                created += len(session.scalars(statement).all())
            return created

    def pending_ids(self, slot: datetime, after: UUID | None, limit: int) -> list[UUID]:
        """Keyset pagination remains stable as consumers remove rows from PENDING."""
        if slot.utcoffset() is None or limit <= 0:
            raise ValueError("Expected an aware slot and positive page size")
        query = select(ScrapeRun.id).join(ScrapeTarget).where(
            ScrapeRun.execution_origin == "SCHEDULED",
            ScrapeRun.scheduled_at == slot.astimezone(timezone.utc), ScrapeRun.status == "PENDING",
        )
        if after is not None:
            query = query.where(ScrapeRun.id > after)
        with self._session_factory() as session:
            now = _now(session)
            if slot > now or not self.schedule.remaining(now, slot):
                return []
            query = query.where(or_(ScrapeTarget.suspended_until.is_(None),
                                    ScrapeTarget.suspended_until <= now), or_(
                ScrapeRun.next_retry_at.is_(None) & (ScrapeRun.scheduled_at >= self.schedule.initial_cutoff(now)),
                (ScrapeRun.next_retry_at <= now) & (ScrapeRun.retry_deadline_at > now)
                & (ScrapeRun.retry_count < self.policy.max_retries),
            ))
            return list(session.scalars(query.order_by(ScrapeRun.id).limit(limit)))

    def claim_pending(
        self, run_id: UUID, slot: datetime, *, worker_id: str | None = None,
        _session: Session | None = None,
    ) -> RunClaim | Literal["FAILED"] | None:
        """Return an owned claim, FAILED for a closed retry, or None for a skip."""
        if worker_id is None:
            worker_id = str(uuid4())
        if not worker_id.strip() or len(worker_id) > 128:
            raise ValueError("Invalid worker identity")
        if slot.utcoffset() is None:
            raise ValueError("Scheduled time must be timezone-aware")
        with self._admission_transaction(_session) as session:
            run = session.scalar(
                select(ScrapeRun).where(
                    ScrapeRun.id == run_id,
                    ScrapeRun.execution_origin == "SCHEDULED",
                    ScrapeRun.scheduled_at == slot.astimezone(timezone.utc),
                    ScrapeRun.status == "PENDING",
                ).with_for_update()
            )
            if run is None:
                raise RunStateError("Scheduled run is no longer pending")
            target = session.get(ScrapeTarget, run.target_id, with_for_update=True)
            if target is None:
                raise LookupError("Scrape target not found")
            now = _now(session)
            retry = run.next_retry_at is not None
            scheduled = _utc(run.scheduled_at)
            if scheduled > now:
                raise RunStateError("Collection slot has not started")
            if not self.schedule.remaining(now, scheduled):
                if retry:
                    run.failure_category = Category.COLLECTION_WINDOW_EXPIRED.value
                    run.error_message = "Collection window closed before retry"
                    self._finish_failure(session, run, target, now, "window_closed", attributable=False)
                    return "FAILED"
                else:
                    self._skip_initial(session, run, now)
                return None
            if not retry and scheduled < self.schedule.initial_cutoff(now):
                self._skip_initial(session, run, now)
                return None
            if retry and (_utc(run.next_retry_at) > now or _utc(run.retry_deadline_at) <= now
                          or run.retry_count >= self.policy.max_retries):
                raise RunStateError("Retry not eligible")
            run.next_retry_at = None
            if not target.is_active:
                run.status = "SKIPPED"
                run.completed_at = now
                run.error_message = "Target deactivated before dispatch"
                return None
            if target.suspended_until is not None:
                blocked = now < _utc(target.suspended_until)
                if not blocked:
                    # Claims serialize on target. Count committed running attempts
                    # without taking another run lock in reverse order.
                    active = session.scalar(select(func.count()).select_from(ScrapeRun).where(
                        ScrapeRun.target_id == target.id, ScrapeRun.status == "RUNNING",
                        ScrapeRun.execution_origin == "SCHEDULED",
                        ScrapeRun.lease_token.is_not(None),
                    ))
                    blocked = active >= self.circuit.probe_limit
                if blocked:
                    run.status = "SKIPPED"
                    run.completed_at = now
                    run.error_message = "Target suspended or probe already running"
                    on_commit(session, run, "circuit_skipped")
                    return None
            run.status = "RUNNING"
            if retry:
                run.retry_count += 1
            run.started_at = run.started_at or now
            # Catch-up admits one late initial collection, never a new retry
            # lifetime. A first claim after the retry deadline has no retries.
            if not retry:
                run.retry_deadline_at = min(scheduled + self.policy.max_age,
                                            self.schedule.closes_at(scheduled))
            run.last_attempt_at = run.last_heartbeat_at = now
            run.lease_expires_at = now + timedelta(seconds=self.lease_seconds)
            run.lease_token = uuid4()
            run.worker_id = worker_id
            on_commit(session, run, "probe_started" if target.suspended_until else "claimed")
            session.expunge(target)
            return RunClaim(target, run.lease_token)

    def renew_lease(self, run_id: UUID, token: UUID, *, finalizing: bool = False) -> datetime:
        if token is None:
            raise RunStateError("Lease token required")
        with self._session_factory() as session, session.begin():
            run = self._lock_run(session, run_id, token, renewal=not finalizing)
            now = _now(session)
            if _utc(run.lease_expires_at) <= now:
                raise RunStateError("Lease expired")
            run.last_heartbeat_at = now
            duration = self.finalization_seconds if finalizing else self.lease_seconds
            deadline = now + timedelta(seconds=duration)
            run.lease_expires_at = max(_utc(run.lease_expires_at), deadline)
            on_commit(session, run, "lease_renewed", level=logging.DEBUG)
            return deadline

    def reconcile_outcome(
        self, run_id: UUID, token: UUID | None, intended: str, attempt: int,
        transition_at: datetime | None,
    ) -> str:
        """A new primary transaction waits for the previous run lock to resolve."""
        with self._session_factory() as session, session.begin():
            row = session.get(ScrapeRun, run_id, with_for_update=True)
            if row is None:
                return "unknown"
            if row.retry_count != attempt:
                return "ownership_lost"
            durable_time = row.next_retry_at if intended == "PENDING" else row.completed_at
            if (row.status == intended and row.lease_token is None and durable_time is not None
                    and transition_at is not None and _utc(durable_time) == _utc(transition_at)):
                return "committed"
            if row.status == "RUNNING" and row.lease_token == token:
                return "rolled_back"
            return "ownership_lost"

    @contextmanager
    def _completion(self, run_id: UUID, token: UUID | None) -> Iterator[tuple[Session, ScrapeRun]]:
        """Reconcile errors during COMMIT only. Body errors roll back normally."""
        committing = False
        try:
            with self._session_factory() as session, session.begin():
                run = self._lock_run(session, run_id, token)
                yield session, run
                session.flush()
                intended, attempt = run.status, run.retry_count
                transition_at = run.next_retry_at if intended == "PENDING" else run.completed_at
                committing = True
        except Exception:
            if not committing:
                raise
            try:
                outcome = self.reconcile_outcome(run_id, token, intended, attempt, transition_at)
            except Exception:
                outcome = "unknown"
            RecoveryEvent("commit_" + outcome, run_id, retry_decision=intended).emit()
            if outcome == "committed":
                return
            if outcome == "rolled_back":
                raise
            if outcome == "ownership_lost":
                raise RunStateError("Durable outcome belongs to another execution") from None
            raise CommitOutcomeUnknown("Unable to confirm scraping commit") from None

    @staticmethod
    def _budget(session: Session, deadline: datetime) -> None:
        remaining = (deadline - _now(session)).total_seconds()
        if remaining <= 0:
            raise RunStateError("Finalization budget elapsed")
        if session.get_bind().dialect.name == "postgresql":
            ms = max(1, min(60000, int(remaining * 1000)))
            session.execute(select(func.set_config("statement_timeout", str(ms), True)))

    def save_results(
        self,
        run_id: UUID,
        observations: Iterable[ExtractionResult | NAVResult],
        *,
        response_code: int | None = None,
        token: UUID | None = None,
    ) -> Literal["SUCCESS", "FAILED"]:
        """Store the complete batch or record an empty extraction as FAILED.

        Invalid values raise before any writes. No observation is filtered out
        or deduplicated. Call record_failure for validation or storage errors.
        """
        rows: list[FundObservation | NAVObservation] = []
        nav_context = Context(prec=24, traps=[Inexact, InvalidOperation])
        for item in observations:
            if rows and isinstance(rows[0], NAVObservation) != isinstance(item, NAVResult):
                raise ValueError("Cannot mix units and NAVs in one collection")
            if isinstance(item, NAVResult):
                price = NAVResult.model_validate(item)
                try:
                    nav = price.closing_nav.quantize(Decimal("1e-10"), context=nav_context)
                except (Inexact, InvalidOperation) as exc:
                    raise ValueError("NAV must fit NUMERIC(24,10) exactly") from exc
                rows.append(NAVObservation(
                    scrape_run_id=run_id, closing_nav=nav,
                    **price.model_dump(exclude={"closing_nav"}),
                ))
                continue
            if not isinstance(item, ExtractionResult):
                raise TypeError("Expected validated ExtractionResult observations")
            if len(item.fund_name) > 255:
                raise ValueError("Fund name exceeds the storage limit of 255 characters")
            rows.append(FundObservation(
                scrape_run_id=run_id,
                fund_name=item.fund_name,
                observation_date=item.observation_date,
                closing_units=_storage_units(item.closing_units),
            ))

        if not rows:
            if token is not None:
                self.fail_attempt(run_id, token, Failure(Category.EMPTY),
                                  "Extraction returned no observations", response_code=response_code)
                return "FAILED"
            self.record_failure(
                run_id, "Extraction returned no observations", response_code=response_code
            )
            return "FAILED"

        # Extend in a separate short transaction. Heartbeats cannot renew a
        # row locked by the final write, nor shorten this extension beforehand.
        deadline = self.renew_lease(run_id, token, finalizing=True) if token is not None else None
        with self._completion(run_id, token) as (session, run):
            if deadline is not None:
                deadline = min(deadline, _utc(run.lease_expires_at))
                self._budget(session, deadline)
            completed_at = self._complete(session, run, response_code, error=None)
            if deadline is not None:
                # The row lock keeps this checked token exclusive through commit.
                self._budget(session, deadline)
                if run.lease_token != token:
                    raise RunStateError("Ownership changed during finalization")
            run.failure_category = None
            if token is not None:
                on_commit(session, run, "success")
            _release(run)
            # The immediate composite FK requires (run_id, SUCCESS) to exist
            # before any child INSERT. This flush does not commit the change.
            session.flush()
            for row in rows:
                if isinstance(row, FundObservation):
                    row.scraped_at = completed_at
            for start in range(0, len(rows), self.batch_size):
                if deadline is not None:
                    self._budget(session, deadline)
                session.add_all(rows[start:start + self.batch_size])
                session.flush()
            if deadline is not None and _now(session) >= deadline:
                RecoveryEvent("stale_write", run_id, run.target_id).emit()
                raise RunStateError("Lease expired during batch write")
        return "SUCCESS"

    def fail_attempt(
        self, run_id: UUID, token: UUID, failure: Failure, message: str, *,
        response_code: int | None = None,
    ) -> Literal["PENDING", "FAILED"]:
        """Re-read durable ownership in a fresh transaction even after a lost commit reply."""
        if token is None or not message.strip() or len(message) > 2000:
            raise ValueError("Expected an owned attempt and a sanitized failure message")
        with self._completion(run_id, token) as (session, run):
            result = self._failed(session, run, failure, message, response_code)
        return result

    def _failed(
        self, session: Session, run: ScrapeRun, failure: Failure, message: str,
        code: int | None, *, expired: bool = False,
    ) -> Literal["PENDING", "FAILED"]:
        target = session.get(ScrapeTarget, run.target_id, with_for_update=True)
        now = _now(session)
        if (_utc(run.lease_expires_at) <= now) != expired:
            raise RunStateError("Lease changed while locking target")
        closing = self.schedule.closes_at(_utc(run.scheduled_at))
        deadline = min(_utc(run.retry_deadline_at), closing)
        if (failure.category in (Category.WORKER_INTERRUPTED, Category.DEPLOYMENT_SHUTDOWN)
                and now >= closing):
            failure = interruption(Category.COLLECTION_WINDOW_EXPIRED)
            message = "Collection window expired during execution"
        due = self.policy.next_retry(
            failure, retry_count=run.retry_count, now=now, deadline=deadline,
        ) if target.is_active else None
        run.failure_category = failure.category.value
        run.error_message = message
        run.response_code = code
        run.next_retry_at = due
        target.last_checked_at = now
        decision = "retry" if due else ("exhausted" if failure.retryable else "permanent")
        if expired:
            on_commit(session, run, "lease_expired", decision=decision)
            if due:
                on_commit(session, run, "job_recovered", decision=decision)
        if failure.category == Category.COOLDOWN:
            on_commit(session, run, "provider_deferred", decision=decision)
        if due is None:
            self._finish_failure(session, run, target, now, decision,
                                 attributable=target.is_active and not expired, expired=expired)
            return "FAILED"
        run.completed_at = None
        run.status = "PENDING"
        on_commit(session, run, "retry_scheduled", decision=decision, expired=expired)
        _release(run)
        return "PENDING"

    def _finish_failure(
        self, session: Session, run: ScrapeRun, target: ScrapeTarget, now: datetime,
        decision: str, *, attributable: bool, expired: bool = False,
    ) -> None:
        """Consume one locked scheduled transition. Only provider outcomes penalize a target."""
        run.status = "FAILED"
        run.completed_at = now
        run.next_retry_at = None
        if attributable:
            self._terminal_failure(session, run, target, now)
        on_commit(session, run, "failed", decision=decision, expired=expired, level=logging.WARNING)
        _release(run)

    @staticmethod
    def _batch(limit: int) -> int:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Recovery batch must contain 1 to 1000 jobs")
        return limit

    def due_retries(self, limit: int = 100) -> list[tuple[UUID, datetime]]:
        """Queue hints only. claim_pending rechecks eligibility under the row lock."""
        with self._session_factory() as session:
            now = _now(session)
            query = select(ScrapeRun.id, ScrapeRun.scheduled_at).join(ScrapeTarget).where(
                or_(ScrapeTarget.suspended_until.is_(None), ScrapeTarget.suspended_until <= now),
                ScrapeRun.execution_origin == "SCHEDULED",
                ScrapeRun.status == "PENDING", ScrapeRun.next_retry_at <= now,
                ScrapeRun.retry_deadline_at > now, ScrapeRun.retry_count < self.policy.max_retries,
            ).order_by(ScrapeRun.next_retry_at, ScrapeRun.id).limit(self._batch(limit))
            return [(key, _utc(slot)) for key, slot in session.execute(query)]

    def recover_expired_leases(self, limit: int = 100, *, run_id: UUID | None = None,
                               _session: Session | None = None) -> int:
        """Recover only leased attempts. Legacy and direct RUNNING rows have no lease."""
        with self._admission_transaction(_session) as session:
            now = _now(session)
            query = select(ScrapeRun).where(
                ScrapeRun.execution_origin == "SCHEDULED",
                ScrapeRun.status == "RUNNING", ScrapeRun.lease_expires_at <= now,
                ScrapeRun.lease_token.is_not(None),
            )
            if run_id is not None:
                query = query.where(ScrapeRun.id == run_id)
            runs = session.scalars(query.order_by(ScrapeRun.lease_expires_at, ScrapeRun.id)
                .limit(self._batch(limit)).with_for_update(skip_locked=True)).all()
            for run in sorted(runs, key=lambda row: row.target_id):
                self._failed(session, run, interruption(Category.WORKER_INTERRUPTED),
                             "Worker lease expired", None, expired=True)
            return len(runs)

    def skip_suspended(self, limit: int = 100, *, _session: Session | None = None) -> int:
        """Retain skipped slot history without consuming queue capacity."""
        with self._admission_transaction(_session) as session:
            now = _now(session)
            rows = session.scalars(select(ScrapeRun).join(ScrapeTarget).where(
                ScrapeRun.execution_origin == "SCHEDULED", ScrapeRun.status == "PENDING",
                ScrapeRun.scheduled_at <= now, ScrapeTarget.suspended_until > now,
            ).order_by(ScrapeRun.scheduled_at, ScrapeRun.id).limit(self._batch(limit))
                .with_for_update(of=ScrapeRun, skip_locked=True)).all()
            count = 0
            for run in sorted(rows, key=lambda r: r.target_id):
                target = session.get(ScrapeTarget, run.target_id, with_for_update=True)
                current = _now(session)
                if target.suspended_until and _utc(target.suspended_until) > current:
                    run.status = "SKIPPED"
                    run.completed_at = current
                    run.next_retry_at = None
                    run.error_message = "Target suspended before dispatch"
                    on_commit(session, run, "circuit_skipped")
                    count += 1
            return count

    def _skip_initial(self, session: Session, run: ScrapeRun, now: datetime) -> None:
        run.status = "SKIPPED"
        run.failure_category = (Category.COLLECTION_WINDOW_EXPIRED.value
                                if now >= self.schedule.closes_at(_utc(run.scheduled_at))
                                else Category.EXPIRED.value)
        run.error_message = "Collection slot expired before dispatch"
        run.completed_at = now
        on_commit(session, run, "pending_expired", decision=run.status)

    def expire_pending(
        self, before: datetime | None = None, limit: int = 100, *, window_closed: bool = False,
        _session: Session | None = None,
    ) -> int:
        """Compute the scheduler cutoff on the database clock unless explicitly supplied."""
        if before is not None and before.utcoffset() is None:
            raise ValueError("Expected aware expiration cutoff")
        with self._admission_transaction(_session) as session:
            now = _now(session)
            if before is None:
                before = self.schedule.initial_cutoff(now)
                window_closed = not self.schedule.remaining(now, now)
            initial = (ScrapeRun.next_retry_at.is_(None)
                       & (ScrapeRun.scheduled_at < min(_utc(before), now)))
            exhausted = (ScrapeRun.next_retry_at.is_not(None) & or_(
                ScrapeRun.retry_deadline_at <= now, ScrapeRun.retry_count >= self.policy.max_retries,
                (ScrapeRun.scheduled_at < min(_utc(before), now)) & window_closed,
            ))
            runs = session.scalars(select(ScrapeRun).where(
                ScrapeRun.execution_origin == "SCHEDULED",
                ScrapeRun.status == "PENDING", or_(initial, exhausted),
            ).order_by(ScrapeRun.scheduled_at, ScrapeRun.id)
                .limit(self._batch(limit)).with_for_update(skip_locked=True)).all()
            for run in sorted(runs, key=lambda r: r.target_id):
                if run.next_retry_at is None:
                    self._skip_initial(session, run, now)
                else:
                    # A stored due time was inside the provider deadline. Missing
                    # it is dispatch delay, not another failed provider attempt.
                    target = session.get(ScrapeTarget, run.target_id, with_for_update=True)
                    exhausted = run.retry_count >= self.policy.max_retries
                    if now >= self.schedule.closes_at(_utc(run.scheduled_at)):
                        run.failure_category = Category.COLLECTION_WINDOW_EXPIRED.value
                        run.error_message = "Collection window closed before retry"
                    self._finish_failure(
                        session, run, target, _now(session),
                        "exhausted" if exhausted else "dispatch_expired",
                        attributable=exhausted and target.is_active,
                    )
                    session.flush()
                    continue
            return len(runs)

    def record_failure(
        self, run_id: UUID, error_message: str, *, response_code: int | None = None,
    ) -> None:
        """Record a failed attempt with a safe, nonempty error supplied by the worker."""
        message = error_message.strip()
        if not message or len(message) > 2000:
            raise ValueError("Error message must contain 1 to 2000 characters")
        with self._completion(run_id, None) as (session, run):
            self._complete(session, run, response_code, error=message)
            on_commit(session, run, "manual_failed", level=logging.WARNING)

    @staticmethod
    def _complete(
        session: Session, run: ScrapeRun, response_code: int | None, *, error: str | None,
    ) -> datetime:
        """Lock the shared target before timestamping concurrent completions."""
        target = session.get(ScrapeTarget, run.target_id, with_for_update=True)
        if target is None:
            raise LookupError("Scrape target not found")
        now = _now(session)
        run.status = "SUCCESS" if error is None else "FAILED"
        run.completed_at = now
        run.response_code = response_code
        run.error_message = error
        target.last_checked_at = now
        if error is None:
            target.last_success_at = now
            if (run.execution_origin == "SCHEDULED" and
                    (target.last_failure_at is None or _utc(run.last_attempt_at) > _utc(target.last_failure_at))):
                if target.suspended_until is not None:
                    on_commit(session, run, "circuit_reset")
                target.consecutive_failures = 0
                target.suspended_until = None
                target.last_failure_category = None
        return now

    def get_observations(self, run_id: UUID) -> list[ExtractionResult]:
        """Read legacy unit observations only."""
        with self._session_factory() as session, session.begin():
            if session.get(ScrapeRun, run_id) is None:
                raise LookupError("Scrape run not found")
            query = (
                select(FundObservation)
                .where(FundObservation.scrape_run_id == run_id)
                .order_by(FundObservation.scraped_at, FundObservation.id)
            )
            return [
                ExtractionResult.model_validate(row, from_attributes=True)
                for row in session.scalars(query)
            ]

    def get_nav_observations(self, run_id: UUID) -> list[NAVResult]:
        """Return every price snapshot with its original source and retrieval time."""
        with self._session_factory() as session, session.begin():
            if session.get(ScrapeRun, run_id) is None:
                raise LookupError("Scrape run not found")
            query = (
                select(NAVObservation)
                .where(NAVObservation.scrape_run_id == run_id)
                .order_by(NAVObservation.scraped_at, NAVObservation.id)
            )
            return [
                NAVResult.model_validate(row, from_attributes=True)
                for row in session.scalars(query)
            ]

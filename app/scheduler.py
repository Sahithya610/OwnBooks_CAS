"""Opt-in daily scheduler for provider-supplied CAS batches."""

import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.services.batch_processor import process_cas_batch


logger = logging.getLogger(__name__)

# Shared PAN-shape rule (kept local so the scheduler stays independent of the
# application-service module): a PAN is sensitive PII and must never act as
# an investor identity key.
_PAN_REFERENCE_PATTERN = re.compile(r"[A-Z]{5}\d{4}[A-Z]")
_DEFAULT_STALE_RECOVERY_AFTER = timedelta(hours=12)


@dataclass(frozen=True)
class SchedulerConfig:
    """Daily schedule settings; scheduling is disabled unless opted in."""

    enabled: bool = False
    daily_time: str | None = None
    timezone: str = "UTC"

    @classmethod
    def from_environment(cls):
        enabled_value = os.getenv("CAS_SCHEDULER_ENABLED", "false").strip().lower()
        if enabled_value not in {"true", "false", "1", "0", "yes", "no"}:
            raise ValueError("CAS_SCHEDULER_ENABLED must be true or false")
        return cls(
            enabled=enabled_value in {"true", "1", "yes"},
            daily_time=os.getenv("CAS_SCHEDULER_DAILY_TIME") or None,
            timezone=os.getenv("CAS_SCHEDULER_TIMEZONE", "UTC"),
        )


class SchedulerExecutionInProgress(RuntimeError):
    """Raised when a manual or scheduled batch overlaps another execution."""


class DailyCASScheduler:
    """Run the existing CAS batch processor on a configurable daily schedule.

    The reports provider returns the batch processor's report input list. The
    legacy reference provider returns matcher rows; an optional database
    provider is forwarded intact so the batch processor can also use its
    as-of NAV lookup. Supplying a ``job_store_factory`` together with a
    host-provided ``scheduled_identity_resolver`` opts the daily run into
    durable, idempotent job processing through ``DatabaseJobStore``; no data
    source, path, credential, or investor identity is ever assumed here.
    """

    def __init__(
        self,
        reports_provider,
        reference_data_provider=None,
        config=None,
        *,
        database_reference_provider=None,
        scheduler_factory=BackgroundScheduler,
        batch_processor=None,
        job_store_factory=None,
        scheduled_identity_resolver=None,
        stale_recovery_after=_DEFAULT_STALE_RECOVERY_AFTER,
    ):
        if not callable(reports_provider):
            raise TypeError("reports_provider must be callable")
        if database_reference_provider is None:
            if not callable(reference_data_provider):
                raise TypeError("reference_data_provider must be callable")
        else:
            for method_name in ("get_reference_data", "get_nav_on_or_before"):
                if not callable(getattr(database_reference_provider, method_name, None)):
                    raise TypeError(
                        "database_reference_provider must provide " + method_name
                    )
            source = getattr(database_reference_provider, "source", None)
            if not isinstance(source, str) or not source.strip():
                raise ValueError(
                    "database_reference_provider must have a reference source"
                )

        # Persistent scheduled processing is opt-in through an explicit job
        # store factory plus a host-supplied trusted identity resolver. One
        # without the other is a configuration error: durable jobs must never
        # be created without a trusted investor identity, and persistent-style
        # scheduled processing must never silently use in-memory tracking.
        if job_store_factory is not None and scheduled_identity_resolver is None:
            raise ValueError(
                "Persistent scheduled processing requires a trusted identity resolver"
            )
        if job_store_factory is None and scheduled_identity_resolver is not None:
            raise ValueError(
                "A scheduled identity resolver requires a job_store_factory"
            )
        if job_store_factory is not None and not callable(job_store_factory):
            raise TypeError("job_store_factory must be callable")
        if (
            scheduled_identity_resolver is not None
            and not callable(scheduled_identity_resolver)
        ):
            raise TypeError("scheduled_identity_resolver must be callable")
        if not isinstance(stale_recovery_after, timedelta) or stale_recovery_after <= timedelta(0):
            raise ValueError("stale_recovery_after must be a positive timedelta")

        self.reports_provider = reports_provider
        self.reference_data_provider = reference_data_provider
        self.database_reference_provider = database_reference_provider
        self.job_store_factory = job_store_factory
        self.scheduled_identity_resolver = scheduled_identity_resolver
        self.stale_recovery_after = stale_recovery_after
        self.config = config or SchedulerConfig.from_environment()
        if not isinstance(self.config, SchedulerConfig):
            raise TypeError("config must be a SchedulerConfig")
        self.scheduler_factory = scheduler_factory
        self.batch_processor = batch_processor or process_cas_batch
        self._scheduler = None
        self._execution_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()

    @staticmethod
    def _parse_daily_time(daily_time):
        if not isinstance(daily_time, str) or not re.fullmatch(
            r"(?:[01]\d|2[0-3]):[0-5]\d", daily_time
        ):
            raise ValueError("daily_time must use 24-hour HH:MM format")
        hour, minute = map(int, daily_time.split(":"))
        return hour, minute

    @property
    def running(self):
        return self._scheduler is not None and self._scheduler.running

    def start(self):
        """Start the daily job when enabled; return False when disabled."""
        if not self.config.enabled:
            logger.info(
                "CAS scheduler remains disabled",
                extra={"event": "cas_scheduler_disabled"},
            )
            return False

        hour, minute = self._parse_daily_time(self.config.daily_time)
        if not isinstance(self.config.timezone, str) or not self.config.timezone.strip():
            raise ValueError("timezone must be a nonempty timezone name")

        with self._lifecycle_lock:
            if self.running:
                return True

            scheduler = self.scheduler_factory(timezone=self.config.timezone)
            trigger = CronTrigger(
                hour=hour,
                minute=minute,
                timezone=self.config.timezone,
            )
            scheduler.add_job(
                self._run_scheduled_job,
                trigger=trigger,
                id="daily_cas_batch",
                name="Daily CAS batch processing",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
            scheduler.start()
            self._scheduler = scheduler

        logger.info(
            "CAS scheduler started",
            extra={
                "event": "cas_scheduler_started",
                "daily_time": self.config.daily_time,
                "timezone": self.config.timezone,
            },
        )
        return True

    def shutdown(self, wait=True):
        """Stop the scheduler cleanly; safe to call before or after start."""
        with self._lifecycle_lock:
            scheduler = self._scheduler
            if scheduler is None or not scheduler.running:
                self._scheduler = None
                return False
            scheduler.shutdown(wait=wait)
            self._scheduler = None

        logger.info(
            "CAS scheduler stopped",
            extra={"event": "cas_scheduler_stopped"},
        )
        return True

    def run_now(self):
        """Synchronously run one provider batch, primarily for manual use/tests."""
        return self._execute_batch(trigger="manual")

    def _execute_batch(self, trigger):
        if not self._execution_lock.acquire(blocking=False):
            raise SchedulerExecutionInProgress(
                "A CAS batch execution is already in progress"
            )

        started = time.perf_counter()
        execution_id = str(uuid.uuid4())
        execution_date = datetime.now().astimezone().isoformat(timespec="seconds")
        logger.info(
            "CAS batch job started",
            extra={"event": "cas_batch_started", "trigger": trigger},
        )
        try:
            reports = self.reports_provider()
            if self.job_store_factory is not None:
                result = self._execute_persistent_batch(reports)
            elif self.database_reference_provider is not None:
                result = self.batch_processor(
                    reports,
                    database_reference_provider=self.database_reference_provider,
                )
            else:
                reference_data = self.reference_data_provider()
                result = self.batch_processor(reports, reference_data=reference_data)
            batch_summary = result.get("summary", {})
            duration = round(time.perf_counter() - started, 6)
            summary = {
                "job_id": execution_id,
                "execution_date": execution_date,
                "total_reports": batch_summary.get("total_reports", len(reports)),
                "successful_reports": batch_summary.get("successful_reports", 0),
                "failed_reports": batch_summary.get("failed_reports", 0),
                "total_holdings_processed": batch_summary.get(
                    "total_holdings_processed", 0
                ),
                "processing_duration_seconds": duration,
                "individual_results": result.get("results", []),
            }
            result["summary"] = {**batch_summary, **summary}
            logger.info(
                "CAS batch job completed",
                extra={
                    "event": "cas_batch_completed",
                    "trigger": trigger,
                    "duration_seconds": duration,
                    "total_reports": summary.get("total_reports", 0),
                    "successful_reports": summary.get("successful_reports", 0),
                    "failed_reports": summary.get("failed_reports", 0),
                    "total_holdings_processed": summary.get(
                        "total_holdings_processed", 0
                    ),
                },
            )
            return result
        except Exception:
            logger.error(
                "CAS batch job failed",
                extra={
                    "event": "cas_batch_failed",
                    "trigger": trigger,
                    "duration_seconds": round(time.perf_counter() - started, 6),
                },
            )
            raise
        finally:
            self._execution_lock.release()

    def _execute_persistent_batch(self, reports):
        """Run the batch with durable jobs, trusted identity, and recovery.

        The job store is created and stale RUNNING claims are recovered
        before processing starts; both failures fail this scheduled run
        closed instead of silently degrading to in-memory tracking. Every
        report must carry a trusted investor identity resolved by the host
        application's resolver before any job is created.
        """
        job_store = self._persistent_job_store()
        self._recover_stale_jobs(job_store)
        identity_by_report = self._validated_scheduled_identities(reports)

        def report_values_provider(report, file_hash):
            investor_ref = identity_by_report.get(id(report))
            if investor_ref is None:
                # Batch validates report shape before calling this provider;
                # an unknown report can only be an internal wiring fault.
                raise ValueError(
                    "Scheduled report is missing trusted investor identity metadata"
                )
            return {
                "filename": report.get("filename"),
                "file_hash": file_hash,
                "investor_ref": investor_ref,
            }

        if self.database_reference_provider is not None:
            return self.batch_processor(
                reports,
                database_reference_provider=self.database_reference_provider,
                job_store=job_store,
                report_values_provider=report_values_provider,
            )
        reference_data = self.reference_data_provider()
        return self.batch_processor(
            reports,
            reference_data=reference_data,
            job_store=job_store,
            report_values_provider=report_values_provider,
        )

    def _persistent_job_store(self):
        try:
            job_store = self.job_store_factory()
            if job_store is None:
                raise RuntimeError("job store factory returned no store")
            return job_store
        except Exception as exc:
            logger.error(
                "Scheduled persistent CAS job store is unavailable",
                extra={"event": "cas_scheduler_job_store_unavailable"},
            )
            raise RuntimeError(
                "Persistent CAS job store is unavailable"
            ) from exc

    def _recover_stale_jobs(self, job_store):
        """Mark stale RUNNING scheduled jobs FAILED so retries can claim them."""
        try:
            recovered = job_store.recover_stale_jobs(self.stale_recovery_after)
        except Exception as exc:
            logger.error(
                "Scheduled stale CAS job recovery failed",
                extra={"event": "cas_scheduler_stale_recovery_failed"},
            )
            raise RuntimeError(
                "Persistent CAS job store is unavailable"
            ) from exc
        if recovered:
            logger.info(
                "Scheduled stale CAS jobs were recovered for retry",
                extra={
                    "event": "cas_scheduler_stale_jobs_recovered",
                    "recovered_jobs": recovered,
                },
            )

    def _validated_scheduled_identities(self, reports):
        """Resolve and validate one trusted investor identity per report."""
        if not isinstance(reports, (list, tuple)):
            raise TypeError("reports provider must return a list or tuple")
        identity_by_report: dict[int, str] = {}
        for report in reports:
            if not isinstance(report, dict):
                raise TypeError("Each scheduled report must be a dictionary")
            try:
                investor_ref = self.scheduled_identity_resolver(report)
            except Exception as exc:
                # Log only the event name; the exception message may contain
                # account metadata and must not appear in structured logs.
                logger.error(
                    "Scheduled identity resolver raised an exception",
                    extra={"event": "cas_scheduler_identity_resolver_failed"},
                )
                raise RuntimeError(
                    "Scheduled report is missing trusted investor identity"
                ) from exc
            if (
                not isinstance(investor_ref, str)
                or not investor_ref.strip()
                or _PAN_REFERENCE_PATTERN.fullmatch(investor_ref.strip().upper())
            ):
                raise RuntimeError(
                    "Scheduled report is missing trusted investor identity"
                )
            identity_by_report[id(report)] = investor_ref.strip()
        return identity_by_report

    def _run_scheduled_job(self):
        """Isolate scheduled job failures from the scheduler's worker thread."""
        try:
            return self._execute_batch(trigger="scheduled")
        except Exception:
            # run_now logs the exception and duration; swallow it so APScheduler
            # records a completed callback and continues future daily runs.
            return None

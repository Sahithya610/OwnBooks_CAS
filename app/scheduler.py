"""Opt-in daily scheduler for provider-supplied CAS batches."""

import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.services.batch_processor import process_cas_batch


logger = logging.getLogger(__name__)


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

    Providers are zero-argument callables. The reports provider returns the
    batch processor's report input list; the reference provider returns matcher
    reference records. No data source, path, or credential is assumed here.
    """

    def __init__(
        self,
        reports_provider,
        reference_data_provider,
        config=None,
        *,
        scheduler_factory=BackgroundScheduler,
        batch_processor=None,
    ):
        if not callable(reports_provider):
            raise TypeError("reports_provider must be callable")
        if not callable(reference_data_provider):
            raise TypeError("reference_data_provider must be callable")

        self.reports_provider = reports_provider
        self.reference_data_provider = reference_data_provider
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

    def _run_scheduled_job(self):
        """Isolate scheduled job failures from the scheduler's worker thread."""
        try:
            return self._execute_batch(trigger="scheduled")
        except Exception:
            # run_now logs the exception and duration; swallow it so APScheduler
            # records a completed callback and continues future daily runs.
            return None

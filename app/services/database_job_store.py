"""Database-backed submission, claim, and terminal persistence for CAS jobs.

The adapter uses short-lived SQLAlchemy sessions to create or find idempotent
jobs, claim them, and persist completion or failure under claim-generation
fencing. Claims are committed before PDF processing; no database session stays
open while a worker processes a PDF.
"""

from contextlib import contextmanager
import re
from datetime import datetime, timedelta
from typing import Any, Callable, Iterator
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models import Job
from app.db.persistence import PersistenceAdapter
from app.db.repositories import JobRepository, ReportRepository
from app.db.session import SessionLocal
from app.privacy import redact_sensitive_cas_payload


class DatabaseJobStore:
    """Persist idempotent job submissions and commit claims before processing.

    ``claim`` accepts the existing idempotency key and an additional
    ``report_values`` mapping for a new key. A caller must provide an opaque
    ``investor_ref``; the adapter never derives it from PAN or other CAS data.

    A successful repository claim moves the database row directly to RUNNING.
    ``claim`` returns the manager-compatible PENDING view for the subsequent
    ``mark_running`` call, while also returning the database status and fencing
    generation. ``mark_running`` verifies that generation instead of issuing a
    second state transition.
    """

    def __init__(self, session_factory: Callable[[], Session] = SessionLocal):
        self.session_factory = session_factory
        # This is only the active worker's fencing token cache. Job state and
        # idempotency are stored in PostgreSQL, not in this dictionary.
        self._claim_generations: dict[str, int] = {}

    @contextmanager
    def _transaction(self) -> Iterator[Session]:
        session = self.session_factory()
        try:
            with session.begin():
                yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def claim(
        self,
        idempotency_key: str,
        *,
        report_values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Create/find a logical job and atomically claim it in one transaction.

        ``report_values`` is required only when the key has no existing job.
        ``process_cas_batch`` supplies it through its injectable
        ``report_values_provider`` when this store is used for a new submission.
        The provider must supply an approved opaque investor reference; this
        store does not derive identity from CAS data.
        """
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("idempotency_key must be a nonempty string")
        idempotency_key = idempotency_key.strip()

        claim_generation: int | None = None
        with self._transaction() as session:
            jobs = JobRepository(session)
            reports = ReportRepository(session)
            job = jobs.get_by_idempotency_key(idempotency_key)

            if job is None:
                values = self._validated_report_values(report_values)
                report = reports.create_snapshot(**values)
                idempotent = jobs.create_idempotent(
                    report.id,
                    idempotency_key,
                    status="PENDING",
                )
                job = idempotent.job
                if not idempotent.created:
                    # Another session won the idempotency race. This
                    # transaction's report is not associated with that job.
                    session.delete(report)
                    session.flush()

            # Refresh with its Result relation for completed-job reuse and
            # failed-with-result retry protection.
            job = jobs.get_by_id(job.id)
            if job is None:
                raise RuntimeError("Job disappeared inside its creation transaction")

            if job.status == "COMPLETED":
                return self._job_payload(job), "completed"
            if job.status == "RUNNING":
                return self._job_payload(job), "running"

            claim_result = jobs.claim(job.id)
            if claim_result.claimed and claim_result.job is not None:
                job = claim_result.job
                claim_generation = job.claim_generation
                payload = self._job_payload(job, manager_status="PENDING")
                disposition = "claimed"
            else:
                job = claim_result.job or job
                payload = self._job_payload(job)
                disposition = self._claim_disposition(claim_result.reason)

        # Install the process-local active lease only after the database
        # transaction has committed successfully.
        if claim_generation is not None:
            self._claim_generations[str(job.id)] = claim_generation
        return payload, disposition

    def mark_running(self, job_id: str | UUID) -> dict[str, Any]:
        """Verify the already committed database claim for this worker."""
        normalized_id = str(job_id)
        generation = self._claim_generations.get(normalized_id)
        if generation is None:
            raise ValueError("No active database claim is held for this job")

        with self._transaction() as session:
            job = JobRepository(session).get_by_id(UUID(normalized_id))
            if (
                job is None
                or job.status != "RUNNING"
                or job.claim_generation != generation
            ):
                raise RuntimeError("Database job claim is no longer owned by this worker")
            return self._job_payload(job, manager_status="RUNNING")

    def complete(
        self,
        job_id: str | UUID,
        result: dict[str, Any],
        processing_counts: dict[str, Any],
        duration_seconds: float,
    ) -> dict[str, Any]:
        """Persist successful output and finish the existing claimed job."""
        normalized_id = str(job_id)
        generation = self._require_generation(normalized_id)
        counts = self._map_processing_counts(processing_counts)
        if not isinstance(result, dict):
            raise ValueError("result must be a dictionary")
        cas_data = result.get("cas_data")
        if not isinstance(cas_data, dict):
            raise ValueError("successful result must contain cas_data")
        processing_result = self._result_with_job_metadata(
            result, processing_counts, duration_seconds
        )

        session = self.session_factory()
        try:
            persisted = PersistenceAdapter(session).persist_claimed_processing(
                job_id=UUID(normalized_id),
                claim_generation=generation,
                cas_data=cas_data,
                processing_result=processing_result,
                items_total=counts["items_total"],
                items_processed=counts["items_processed"],
                items_failed=counts["items_failed"],
            )
            payload = self._job_payload(persisted.job, manager_status="COMPLETED")
        except Exception:
            # persist_claimed_processing rolled back its _atomic() block on
            # failure, so the job is back to RUNNING and no result row
            # exists. Record a durable failure using a fresh session so the
            # job is not left RUNNING indefinitely.
            logger.error(
                "CAS persistence failed after successful processing; recording failure",
                extra={"event": "cas_job_persistence_failed", "job_id": normalized_id},
            )
            try:
                fail_session = self.session_factory()
                try:
                    PersistenceAdapter(fail_session).persist_claimed_failure(
                        job_id=UUID(normalized_id),
                        claim_generation=generation,
                        error_code="PERSISTENCE_FAILED",
                        error_message="CAS result persistence failed after processing",
                        items_total=counts["items_total"],
                        items_processed=counts["items_processed"],
                        items_failed=counts["items_total"],
                    )
                except Exception:
                    fail_session.rollback()
                    raise
                finally:
                    fail_session.close()
            except Exception as fail_exc:
                logger.error(
                    "CAS failure record also failed; job may remain RUNNING",
                    extra={
                        "event": "cas_job_persistence_failure_unrecoverable",
                        "job_id": normalized_id,
                    },
                )
                raise RuntimeError(
                    "CAS persistence failed and the failure could not be recorded"
                ) from fail_exc
            self._claim_generations.pop(normalized_id, None)
            raise
        finally:
            session.close()

        self._claim_generations.pop(normalized_id, None)
        return payload
        return payload

    def fail(
        self,
        job_id: str | UUID,
        processing_counts: dict[str, Any],
        duration_seconds: float,
        result: dict[str, Any] | None = None,
        *,
        error_code: str = "PROCESSING_FAILED",
        error_message: str = "CAS report processing failed",
    ) -> dict[str, Any]:
        """Persist failure metadata and finish the existing claimed job.

        If ``result`` is supplied, it is stored as the job's one Result row.
        Under the repository's existing policy that makes this failed job
        non-retryable. Omitting it leaves the failed job eligible for retry.
        """
        normalized_id = str(job_id)
        generation = self._require_generation(normalized_id)
        counts = self._map_processing_counts(processing_counts)
        if not isinstance(error_code, str) or not error_code.strip():
            raise ValueError("error_code must be a nonempty string")
        if not isinstance(error_message, str) or not error_message.strip():
            raise ValueError("error_message must be a nonempty string")
        if len(error_code) > 100 or len(error_message) > 500:
            raise ValueError("error_code or error_message exceeds the database field limit")
        if result is not None and not isinstance(result, dict):
            raise ValueError("result must be a dictionary or null")

        processing_result = (
            self._result_with_job_metadata(result, processing_counts, duration_seconds)
            if result is not None
            else None
        )
        session = self.session_factory()
        try:
            job = PersistenceAdapter(session).persist_claimed_failure(
                job_id=UUID(normalized_id),
                claim_generation=generation,
                processing_result=processing_result,
                items_total=counts["items_total"],
                items_processed=counts["items_processed"],
                items_failed=counts["items_failed"],
                error_code=error_code.strip(),
                error_message=error_message.strip(),
            )
            payload = self._job_payload(job, manager_status="FAILED")
        finally:
            session.close()

        self._claim_generations.pop(normalized_id, None)
        return payload

    def recover_stale_jobs(
        self, stale_after: timedelta, *, now: datetime | None = None
    ) -> int:
        """Fail stale RUNNING jobs so a later claim can retry them.

        Recovery runs in its own short transaction and never touches this
        worker's active claim-generation cache; only jobs whose claims are
        genuinely stale are affected.
        """
        if not isinstance(stale_after, timedelta) or stale_after <= timedelta(0):
            raise ValueError("stale_after must be a positive timedelta")
        with self._transaction() as session:
            return JobRepository(session).recover_stale_running(
                stale_after, now=now
            )

    def _require_generation(self, job_id: str) -> int:
        generation = self._claim_generations.get(job_id)
        if generation is None:
            raise ValueError("No active database claim is held for this job")
        return generation

    @staticmethod
    def _map_processing_counts(counts: dict[str, Any]) -> dict[str, int]:
        """Map batch holding counts to the job's total/processed/failed columns.

        One database item is one holding. Matching outcomes count as processed;
        any holding not represented in matched/unmatched is counted as failed.
        The full four-key batch breakdown is retained in Result JSON metadata.
        """
        if not isinstance(counts, dict):
            raise ValueError("processing_counts must be a dictionary")
        names = (
            "holdings_processed",
            "transactions_processed",
            "matched_holdings",
            "unmatched_holdings",
        )
        normalized: dict[str, int] = {}
        for name in names:
            value = counts.get(name, 0)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"processing_counts[{name!r}] must be a nonnegative integer")
            normalized[name] = value

        items_total = normalized["holdings_processed"]
        items_processed = normalized["matched_holdings"] + normalized["unmatched_holdings"]
        if items_processed > items_total:
            raise ValueError("matching counts cannot exceed holdings_processed")
        return {
            "items_total": items_total,
            "items_processed": items_processed,
            "items_failed": items_total - items_processed,
        }

    @staticmethod
    def _result_with_job_metadata(
        result: dict[str, Any],
        processing_counts: dict[str, Any],
        duration_seconds: float,
    ) -> dict[str, Any]:
        if isinstance(duration_seconds, bool) or not isinstance(
            duration_seconds, (int, float)
        ) or duration_seconds < 0:
            raise ValueError("duration_seconds must be a nonnegative number")
        # Strip raw PAN, investor names and folio numbers before the payload
        # reaches ``Result.result_json``. Hashed folio identities, holdings,
        # transactions and statement metadata are preserved unchanged so the
        # historical comparison pipeline keeps working.
        wrapped = redact_sensitive_cas_payload(result)
        wrapped["_job_metadata"] = {
            "processing_counts": dict(processing_counts),
            "reported_duration_seconds": float(duration_seconds),
        }
        return wrapped

    @staticmethod
    def _validated_report_values(values: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(values, dict):
            raise ValueError("report_values are required when creating a new job")
        required = {"filename", "file_hash", "investor_ref"}
        missing = required - values.keys()
        if missing:
            raise ValueError(
                "report_values is missing: " + ", ".join(sorted(missing))
            )
        allowed = required | {"description", "status"}
        unexpected = values.keys() - allowed
        if unexpected:
            raise ValueError(
                "Unsupported report fields: " + ", ".join(sorted(unexpected))
            )
        investor_ref = values["investor_ref"]
        if not isinstance(investor_ref, str) or not investor_ref.strip():
            raise ValueError("investor_ref must be a nonempty opaque string")
        if re.fullmatch(r"[A-Z]{5}\d{4}[A-Z]", investor_ref.strip().upper()):
            raise ValueError("Raw PAN values cannot be stored as investor_ref")
        return dict(values)

    @staticmethod
    def _claim_disposition(reason: str) -> str:
        if reason == "completed":
            return "completed"
        if reason == "already_running":
            return "running"
        # In particular, result_exists means the persisted policy rejects a
        # failed-job retry. The current batch processor has no branch for this
        # disposition; batch integration must handle it before wiring this in.
        return "not_claimable"

    @staticmethod
    def _job_payload(job: Job, *, manager_status: str | None = None) -> dict[str, Any]:
        status = manager_status or job.status
        result_json = dict(job.result.result_json) if job.result is not None else None
        metadata = result_json.pop("_job_metadata", {}) if result_json is not None else {}
        return {
            "job_id": str(job.id),
            "report_id": str(job.report_id),
            "idempotency_key": job.idempotency_key,
            "status": status,
            "database_status": job.status,
            "attempts": job.attempts,
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "completed_at": job.finished_at.isoformat() if job.finished_at else None,
            "duration_seconds": (
                float(job.duration_seconds)
                if job.duration_seconds is not None
                else None
            ),
            # The original four counters are returned from Result metadata;
            # these fields expose the persisted three-counter summary.
            "processing_counts": metadata.get("processing_counts", {}),
            "database_processing_counts": {
                "items_total": job.items_total,
                "items_processed": job.items_processed,
                "items_failed": job.items_failed,
            },
            "result": result_json,
            "claim_generation": job.claim_generation,
        }

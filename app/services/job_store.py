"""Job storage contracts and a thread-safe in-memory implementation."""

import copy
import threading
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Protocol


class JobStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


DATABASE_JOB_STATUS = {
    JobStatus.PENDING.value: "QUEUED",
    JobStatus.RUNNING.value: "RUNNING",
    JobStatus.COMPLETED.value: "COMPLETED",
    JobStatus.FAILED.value: "FAILED",
}


class JobStorage(Protocol):
    """Atomic operations required of a future persistent job store."""

    def claim(self, idempotency_key):
        """Return ``(job, disposition)`` for claimed/completed/running jobs."""
        ...

    def mark_running(self, job_id):
        ...

    def complete(self, job_id, result, processing_counts, duration_seconds):
        ...

    def fail(self, job_id, processing_counts, duration_seconds, result=None):
        ...


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class InMemoryJobStore:
    """Thread-safe job store; state is limited to this Python process lifetime."""

    def __init__(self):
        self._lock = threading.RLock()
        self._jobs_by_key = {}
        self._jobs_by_id = {}

    def claim(self, idempotency_key):
        with self._lock:
            job = self._jobs_by_key.get(idempotency_key)
            if job is not None and job["status"] == JobStatus.COMPLETED.value:
                return copy.deepcopy(job), "completed"
            if job is not None and job["status"] in {
                JobStatus.PENDING.value,
                JobStatus.RUNNING.value,
            }:
                return copy.deepcopy(job), "running"

            now = _utc_now()
            if job is None:
                job = {
                    "job_id": str(uuid.uuid4()),
                    "idempotency_key": idempotency_key,
                    "status": JobStatus.PENDING.value,
                    "attempts": 0,
                    "created_at": now,
                    "started_at": None,
                    "completed_at": None,
                    "duration_seconds": None,
                    "processing_counts": {},
                    "result": None,
                }
                self._jobs_by_key[idempotency_key] = job
                self._jobs_by_id[job["job_id"]] = job

            job.update({
                "status": JobStatus.PENDING.value,
                "attempts": job["attempts"] + 1,
                "started_at": None,
                "completed_at": None,
                "duration_seconds": None,
                "processing_counts": {},
                "result": None,
            })
            return copy.deepcopy(job), "claimed"

    def mark_running(self, job_id):
        with self._lock:
            job = self._jobs_by_id[job_id]
            if job["status"] != JobStatus.PENDING.value:
                raise ValueError("Only pending jobs can be marked running")
            job["status"] = JobStatus.RUNNING.value
            job["started_at"] = _utc_now()
            return copy.deepcopy(job)

    def complete(self, job_id, result, processing_counts, duration_seconds):
        return self._finish(
            job_id,
            JobStatus.COMPLETED,
            processing_counts,
            duration_seconds,
            result=result,
        )

    def fail(self, job_id, processing_counts, duration_seconds, result=None):
        return self._finish(
            job_id,
            JobStatus.FAILED,
            processing_counts,
            duration_seconds,
            result=result,
        )

    def _finish(self, job_id, status, processing_counts, duration_seconds, result):
        with self._lock:
            job = self._jobs_by_id[job_id]
            job.update({
                "status": status.value,
                "completed_at": _utc_now(),
                "duration_seconds": round(float(duration_seconds), 6),
                "processing_counts": copy.deepcopy(processing_counts),
                "result": copy.deepcopy(result),
            })
            return copy.deepcopy(job)

    def get_by_key(self, idempotency_key):
        with self._lock:
            job = self._jobs_by_key.get(idempotency_key)
            return copy.deepcopy(job) if job is not None else None

    def get_by_id(self, job_id):
        with self._lock:
            job = self._jobs_by_id.get(job_id)
            return copy.deepcopy(job) if job is not None else None

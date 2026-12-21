"""Persistent job lifecycle tests isolated from the configured database."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import sqlite3

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import Job, Report, Result
from app.db.repositories.job import JobRepository
from app.db.session import Base


@pytest.fixture
def job_session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _create_report(session):
    report = Report(
        file_hash="f" * 64,
        filename="job-test.pdf",
        investor_ref="JOB-TEST",
    )
    session.add(report)
    session.flush()
    return report


def test_job_fields_persist_across_sessions(job_session_factory):
    with job_session_factory() as session:
        report = _create_report(session)
        repository = JobRepository(session)
        created = repository.create_idempotent(
            report.id,
            "job-key-1",
            items_total=8,
        )
        job_id = created.job.id
        claimed = repository.claim(job_id)
        assert claimed.claimed
        finished = repository.finish(
            job_id,
            claimed.job.claim_generation,
            status="COMPLETED",
            now=claimed.job.started_at + timedelta(seconds=5),
            items_total=8,
            items_processed=7,
            items_failed=1,
        )
        assert finished.finished
        session.commit()

    with job_session_factory() as session:
        persisted = JobRepository(session).get_by_id(job_id)
        assert persisted is not None
        assert persisted.idempotency_key == "job-key-1"
        assert persisted.status == "COMPLETED"
        assert persisted.created_at is not None
        assert persisted.duration_seconds == Decimal("5.000")
        assert (persisted.items_total, persisted.items_processed, persisted.items_failed) == (8, 7, 1)


def test_duplicate_idempotency_key_returns_existing_logical_job(job_session_factory):
    with job_session_factory() as session:
        report = _create_report(session)
        repository = JobRepository(session)
        first = repository.create_idempotent(report.id, "stable-key")
        session.commit()
        first_id = first.job.id

    with job_session_factory() as session:
        report = session.scalar(select(Report))
        duplicate = JobRepository(session).create_idempotent(report.id, "stable-key")

        assert duplicate.created is False
        assert duplicate.job.id == first_id
        assert session.scalar(select(Job.id)) == first_id


def test_sqlite_locked_insert_retries_without_poisoning_session(job_session_factory, monkeypatch):
    with job_session_factory() as session:
        report = _create_report(session)
        session.commit()
        original_flush = session.flush
        lock_once = {"raised": False}

        def flush_with_one_transient_lock(*args, **kwargs):
            if not lock_once["raised"] and any(
                isinstance(item, Job) for item in session.new
            ):
                lock_once["raised"] = True
                raise OperationalError(
                    "INSERT INTO jobs",
                    {},
                    sqlite3.OperationalError("database is locked"),
                )
            return original_flush(*args, **kwargs)

        monkeypatch.setattr(session, "flush", flush_with_one_transient_lock)
        result = JobRepository(session).create_idempotent(report.id, "lock-retry")

        assert lock_once["raised"] is True
        assert result.created is True
        assert JobRepository(session).get_by_id(result.job.id) is not None


def test_completed_idempotent_job_is_skipped(job_session_factory):
    with job_session_factory() as session:
        report = _create_report(session)
        repository = JobRepository(session)
        created = repository.create_idempotent(
            report.id, "completed-key", status="COMPLETED"
        )
        duplicate = repository.create_idempotent(report.id, "completed-key")
        claim = repository.claim(created.job.id)

        assert duplicate.already_completed is True
        assert claim.claimed is False
        assert claim.reason == "completed"
        assert claim.job.attempts == 0


def test_failed_job_can_be_retried_without_losing_error_context(job_session_factory):
    with job_session_factory() as session:
        report = _create_report(session)
        repository = JobRepository(session)
        job = repository.create(
            report.id,
            idempotency_key="retry-key",
            status="FAILED",
            attempts=1,
            error_code="TEMPORARY_FAILURE",
            error_message="First run failed",
        )
        claimed = repository.claim(job.id)

        assert claimed.claimed is True
        assert claimed.job.status == "RUNNING"
        assert claimed.job.attempts == 2
        assert claimed.job.error_code == "TEMPORARY_FAILURE"
        assert claimed.job.error_message == "First run failed"


def test_failed_job_with_result_cannot_be_retried(job_session_factory):
    with job_session_factory() as session:
        report = _create_report(session)
        job = JobRepository(session).create(
            report.id,
            idempotency_key="failed-has-result",
            status="FAILED",
        )
        job.result = Result(
            schema_version="1.0",
            result_json={"existing": True},
        )
        session.flush()

        claim = JobRepository(session).claim(job.id)

        assert claim.claimed is False
        assert claim.reason == "result_exists"
        assert claim.job.attempts == 0


def test_two_independent_sessions_cannot_claim_same_job(job_session_factory):
    with job_session_factory() as setup_session:
        report = _create_report(setup_session)
        job = JobRepository(setup_session).create(
            report.id, idempotency_key="claim-once", status="PENDING"
        )
        job_id = job.id
        setup_session.commit()

    with job_session_factory() as first_session, job_session_factory() as second_session:
        first = JobRepository(first_session).claim(job_id)
        first_session.commit()
        second = JobRepository(second_session).claim(job_id)
        second_session.commit()

        assert first.claimed is True
        assert second.claimed is False
        assert second.reason == "already_running"
        with job_session_factory() as verify_session:
            persisted = JobRepository(verify_session).get_by_id(job_id)
            assert persisted.attempts == 1


def test_recovery_and_reassignment_fence_the_old_worker(job_session_factory):
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    with job_session_factory() as setup_session:
        report = _create_report(setup_session)
        job = JobRepository(setup_session).create(
            report.id, idempotency_key="fenced-job", status="PENDING"
        )
        job_id = job.id
        setup_session.commit()

    with job_session_factory() as old_worker:
        first = JobRepository(old_worker).claim(job_id, now=now - timedelta(hours=1))
        assert first.claimed
        old_generation = first.job.claim_generation
        old_worker.commit()

    with job_session_factory() as recovery_session:
        assert JobRepository(recovery_session).recover_stale_running(
            timedelta(minutes=15), now=now
        ) == 1
        recovery_session.commit()

    with job_session_factory() as new_worker:
        second = JobRepository(new_worker).claim(job_id, now=now)
        assert second.claimed
        new_generation = second.job.claim_generation
        assert new_generation == old_generation + 1

        repository = JobRepository(new_worker)
        assert repository.touch_heartbeat(job_id, old_generation, now=now) is False
        stale_finish = repository.finish(
            job_id, old_generation, status="COMPLETED", now=now
        )
        assert stale_finish.finished is False
        assert stale_finish.reason == "ownership_lost"

        current_finish = repository.finish(
            job_id,
            new_generation,
            status="COMPLETED",
            now=now + timedelta(seconds=3),
            items_total=2,
            items_processed=2,
            items_failed=0,
        )
        assert current_finish.finished is True
        assert current_finish.job.duration_seconds == Decimal("3.000")


def test_stale_recovery_marks_only_jobs_without_recent_heartbeat(job_session_factory):
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    with job_session_factory() as session:
        report = _create_report(session)
        stale = Job(
            report_id=report.id,
            status="RUNNING",
            attempts=1,
            started_at=now - timedelta(hours=1),
            heartbeat_at=now - timedelta(hours=1),
            error_code="EARLIER_ERROR",
            error_message="Keep this diagnostic",
        )
        active = Job(
            report_id=report.id,
            status="RUNNING",
            attempts=1,
            started_at=now - timedelta(hours=1),
            heartbeat_at=now - timedelta(minutes=1),
        )
        session.add_all([stale, active])
        session.flush()
        stale_id, active_id = stale.id, active.id

        recovered = JobRepository(session).recover_stale_running(
            timedelta(minutes=15), now=now
        )
        assert JobRepository(session).get_by_id(stale_id).status == "FAILED"
        assert JobRepository(session).get_by_id(active_id).status == "RUNNING"
        session.commit()

    with job_session_factory() as session:
        stale = JobRepository(session).get_by_id(stale_id)
        active = JobRepository(session).get_by_id(active_id)
        assert recovered == 1
        assert stale.status == "FAILED"
        assert stale.recovery_count == 1
        assert stale.last_recovered_at is not None
        assert stale.error_code == "EARLIER_ERROR"
        assert stale.error_message == "Keep this diagnostic"
        assert active.status == "RUNNING"
        assert active.recovery_count == 0


def test_running_job_heartbeat_blocks_stale_recovery(job_session_factory):
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    with job_session_factory() as session:
        report = _create_report(session)
        repository = JobRepository(session)
        job = repository.create(
            report.id,
            status="RUNNING",
            started_at=now - timedelta(hours=1),
            heartbeat_at=now - timedelta(hours=1),
        )
        assert repository.touch_heartbeat(
            job.id, job.claim_generation, now=now - timedelta(minutes=1)
        )
        recovered = repository.recover_stale_running(timedelta(minutes=15), now=now)

        assert recovered == 0
        assert repository.get_by_id(job.id).status == "RUNNING"


def test_update_status_preserves_errors_and_can_clear_them_explicitly(job_session_factory):
    with job_session_factory() as session:
        report = _create_report(session)
        repository = JobRepository(session)
        job = repository.create(
            report.id,
            status="QUEUED",
            error_code="OLD_ERROR",
            error_message="Keep this until explicitly cleared",
        )

        updated = repository.update_status(job, status="PENDING")
        assert updated.status == "PENDING"
        assert job.error_code == "OLD_ERROR"
        assert job.error_message == "Keep this until explicitly cleared"

        repository.update_status(job, status="QUEUED", clear_errors=True)
        assert job.error_code is None
        assert job.error_message is None


@pytest.mark.parametrize("current_status", ["RUNNING", "COMPLETED", "FAILED", "PARTIAL"])
@pytest.mark.parametrize("requested_status", ["QUEUED", "PENDING"])
def test_update_status_cannot_reset_lifecycle_managed_jobs(
    job_session_factory, current_status, requested_status
):
    with job_session_factory() as session:
        report = _create_report(session)
        repository = JobRepository(session)
        job = repository.create(report.id, status=current_status)

        with pytest.raises(ValueError, match="cannot change a job after it leaves"):
            repository.update_status(job, status=requested_status)

        session.refresh(job)
        assert job.status == current_status


def test_update_status_uses_persisted_state_when_orm_job_is_stale(job_session_factory):
    with job_session_factory() as setup_session:
        report = _create_report(setup_session)
        job = JobRepository(setup_session).create(
            report.id, status="PENDING", idempotency_key="stale-update-key"
        )
        job_id = job.id
        setup_session.commit()

    with job_session_factory() as stale_session, job_session_factory() as worker_session:
        stale_job = JobRepository(stale_session).get_by_id(job_id)
        # End the read transaction but retain the loaded object, then let a
        # separate session claim it. update_status must check the DB state.
        stale_session.commit()
        claim = JobRepository(worker_session).claim(job_id)
        assert claim.claimed
        worker_session.commit()

        with pytest.raises(ValueError, match="cannot change a job after it leaves"):
            JobRepository(stale_session).update_status(stale_job, status="QUEUED")

        stale_session.rollback()
        assert JobRepository(stale_session).get_by_id(job_id).status == "RUNNING"


def test_completed_job_cannot_be_reset_or_claimed_again(job_session_factory):
    with job_session_factory() as session:
        report = _create_report(session)
        repository = JobRepository(session)
        job = repository.create(
            report.id, status="PENDING", idempotency_key="completed-cannot-requeue"
        )
        claim = repository.claim(job.id)
        assert claim.claimed
        completed = repository.finish(
            job.id,
            claim.job.claim_generation,
            status="COMPLETED",
        )
        assert completed.finished

        for requested_status in ("QUEUED", "PENDING"):
            with pytest.raises(ValueError, match="cannot change a job after it leaves"):
                repository.update_status(completed.job, status=requested_status)

        next_claim = repository.claim(job.id)
        assert next_claim.claimed is False
        assert next_claim.reason == "completed"
        assert next_claim.job.status == "COMPLETED"


def test_update_status_rejects_terminal_transition_without_claim(job_session_factory):
    with job_session_factory() as session:
        report = _create_report(session)
        job = JobRepository(session).create(report.id)
        with pytest.raises(ValueError, match="Use claim\(\) and finish\(\)"):
            JobRepository(session).update_status(job, status="COMPLETED")


@pytest.mark.parametrize("current_status", ["PENDING", "QUEUED"])
@pytest.mark.parametrize("requested_status", ["PENDING", "QUEUED"])
def test_update_status_allows_pending_and_queued_maintenance_updates(
    job_session_factory, current_status, requested_status
):
    with job_session_factory() as session:
        report = _create_report(session)
        job = JobRepository(session).create(report.id, status=current_status)

        updated = JobRepository(session).update_status(
            job, status=requested_status, items_total=3
        )

        assert updated.status == requested_status
        assert updated.items_total == 3


@pytest.mark.parametrize("status", ["PENDING", "QUEUED", "PARTIAL", "RUNNING", "COMPLETED", "FAILED"])
def test_new_and_legacy_pipeline_statuses_remain_supported(job_session_factory, status):
    with job_session_factory() as session:
        report = _create_report(session)
        job = JobRepository(session).create(report.id, status=status)
        session.flush()

        assert JobRepository(session).get_by_id(job.id).status == status

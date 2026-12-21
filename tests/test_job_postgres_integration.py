"""PostgreSQL-only integration tests for persistent job operations.

Set POSTGRES_TEST_DATABASE_URL to a dedicated, migrated PostgreSQL test
database before running this module. This module never uses DATABASE_URL.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.models import Job, Report
from app.db.repositories.job import JobRepository


def _postgres_session_factory(isolation_level: str | None = None):
    database_url = os.environ.get("POSTGRES_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("POSTGRES_TEST_DATABASE_URL is required for this integration test")

    engine_options = {"pool_pre_ping": True}
    if isolation_level is not None:
        engine_options["isolation_level"] = isolation_level
    engine = create_engine(database_url, **engine_options)
    if engine.dialect.name != "postgresql":
        engine.dispose()
        pytest.fail("POSTGRES_TEST_DATABASE_URL must point to a PostgreSQL database")
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def postgres_session_factory():
    engine, factory = _postgres_session_factory()
    try:
        yield factory
    finally:
        engine.dispose()


@pytest.fixture
def postgres_read_committed_session_factory():
    engine, factory = _postgres_session_factory("READ COMMITTED")
    try:
        yield factory
    finally:
        engine.dispose()


def test_two_postgresql_workers_only_one_claims_job(postgres_session_factory):
    """Concurrent conditional updates must grant exactly one claim owner."""
    report_id = None
    job_id = None

    try:
        with postgres_session_factory() as session:
            report = Report(
                file_hash=uuid4().hex + uuid4().hex,
                filename="postgres-job-claim-test.pdf",
                investor_ref=f"PG-JOB-CLAIM-{uuid4().hex}",
            )
            session.add(report)
            session.flush()
            report_id = report.id

            job = JobRepository(session).create(
                report.id,
                status="PENDING",
                idempotency_key=f"pg-concurrent-claim-{uuid4().hex}",
            )
            job_id = job.id
            session.commit()

        start_together = Barrier(2)

        def attempt_claim():
            # Each worker gets its own SQLAlchemy session and connection.
            with postgres_session_factory() as worker_session:
                start_together.wait(timeout=10)
                result = JobRepository(worker_session).claim(job_id)
                worker_session.commit()
                return result.claimed, result.reason

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(lambda _: attempt_claim(), range(2)))

        assert sum(claimed for claimed, _ in outcomes) == 1
        assert sorted(reason for _, reason in outcomes) == ["already_running", "claimed"]

        with postgres_session_factory() as verify_session:
            persisted = verify_session.scalars(
                select(Job).where(Job.id == job_id)
            ).one()
            assert persisted.status == "RUNNING"
            assert persisted.attempts == 1
            assert persisted.claim_generation == 1
    finally:
        # Delete only the rows created by this test. The dedicated database
        # must already have the project schema; this test performs no DDL.
        if job_id is not None or report_id is not None:
            with postgres_session_factory() as cleanup_session:
                if job_id is not None:
                    job = cleanup_session.get(Job, job_id)
                    if job is not None:
                        cleanup_session.delete(job)
                if report_id is not None:
                    report = cleanup_session.get(Report, report_id)
                    if report is not None:
                        cleanup_session.delete(report)
                cleanup_session.commit()


def test_postgresql_concurrent_idempotent_creation_returns_one_job(
    postgres_read_committed_session_factory,
):
    """Concurrent inserts of one key resolve to one logical job at READ COMMITTED."""
    report_id = None
    idempotency_key = f"pg-concurrent-idempotency-{uuid4().hex}"

    try:
        with postgres_read_committed_session_factory() as setup_session:
            report = Report(
                file_hash=uuid4().hex + uuid4().hex,
                filename="postgres-idempotency-test.pdf",
                investor_ref=f"PG-IDEMPOTENCY-{uuid4().hex}",
            )
            setup_session.add(report)
            setup_session.commit()
            report_id = report.id

        start_together = Barrier(2)

        def create_idempotently():
            with postgres_read_committed_session_factory() as worker_session:
                start_together.wait(timeout=10)
                result = JobRepository(worker_session).create_idempotent(
                    report_id,
                    idempotency_key,
                )
                # A duplicate-key error must not leave this session unusable.
                assert worker_session.scalar(select(1)) == 1
                worker_session.commit()
                return result.job.id, result.created

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(lambda _: create_idempotently(), range(2)))

        job_ids = {job_id for job_id, _ in outcomes}
        assert len(job_ids) == 1
        assert sum(created for _, created in outcomes) == 1
        assert sum(not created for _, created in outcomes) == 1

        with postgres_read_committed_session_factory() as verify_session:
            matching_jobs = verify_session.scalars(
                select(Job).where(Job.idempotency_key == idempotency_key)
            ).all()
            assert len(matching_jobs) == 1
            assert matching_jobs[0].id in job_ids
    finally:
        # The key is unique to this test, so only its job can be deleted here.
        if report_id is not None:
            with postgres_read_committed_session_factory() as cleanup_session:
                test_jobs = cleanup_session.scalars(
                    select(Job).where(Job.idempotency_key == idempotency_key)
                ).all()
                for job in test_jobs:
                    cleanup_session.delete(job)
                report = cleanup_session.get(Report, report_id)
                if report is not None:
                    cleanup_session.delete(report)
                cleanup_session.commit()


def test_postgresql_active_heartbeat_prevents_stale_recovery(
    postgres_session_factory,
):
    """A recent heartbeat keeps a RUNNING PostgreSQL job active."""
    report_id = None
    job_id = None
    now = datetime.now(timezone.utc)

    try:
        with postgres_session_factory() as setup_session:
            report = Report(
                file_hash=uuid4().hex + uuid4().hex,
                filename="postgres-heartbeat-active-test.pdf",
                investor_ref=f"PG-HEARTBEAT-ACTIVE-{uuid4().hex}",
            )
            setup_session.add(report)
            setup_session.flush()
            report_id = report.id
            job = JobRepository(setup_session).create(
                report.id,
                status="PENDING",
                idempotency_key=f"pg-heartbeat-active-{uuid4().hex}",
            )
            job_id = job.id
            setup_session.commit()

        with postgres_session_factory() as claim_session:
            claim = JobRepository(claim_session).claim(
                job_id, now=now - timedelta(hours=1)
            )
            assert claim.claimed
            generation = claim.job.claim_generation
            claim_session.commit()

        with postgres_session_factory() as heartbeat_session:
            assert JobRepository(heartbeat_session).touch_heartbeat(
                job_id,
                generation,
                now=now - timedelta(minutes=1),
            )
            heartbeat_session.commit()

        with postgres_session_factory() as recovery_session:
            recovered = JobRepository(recovery_session).recover_stale_running(
                timedelta(minutes=15), now=now
            )
            recovery_session.commit()

        assert recovered == 0
        with postgres_session_factory() as verify_session:
            persisted = verify_session.get(Job, job_id)
            assert persisted.status == "RUNNING"
            assert persisted.heartbeat_at is not None
            assert persisted.recovery_count == 0
            assert persisted.last_recovered_at is None
    finally:
        if job_id is not None or report_id is not None:
            with postgres_session_factory() as cleanup_session:
                if job_id is not None:
                    job = cleanup_session.get(Job, job_id)
                    if job is not None:
                        cleanup_session.delete(job)
                if report_id is not None:
                    report = cleanup_session.get(Report, report_id)
                    if report is not None:
                        cleanup_session.delete(report)
                cleanup_session.commit()


def test_postgresql_stale_running_job_is_recovered(
    postgres_session_factory,
):
    """A job whose heartbeat exceeds the timeout is marked FAILED by recovery."""
    report_id = None
    job_id = None
    now = datetime.now(timezone.utc)
    stale_heartbeat = now - timedelta(hours=1)

    try:
        with postgres_session_factory() as setup_session:
            report = Report(
                file_hash=uuid4().hex + uuid4().hex,
                filename="postgres-heartbeat-stale-test.pdf",
                investor_ref=f"PG-HEARTBEAT-STALE-{uuid4().hex}",
            )
            setup_session.add(report)
            setup_session.flush()
            report_id = report.id
            job = JobRepository(setup_session).create(
                report.id,
                status="PENDING",
                idempotency_key=f"pg-heartbeat-stale-{uuid4().hex}",
            )
            job_id = job.id
            setup_session.commit()

        with postgres_session_factory() as claim_session:
            claim = JobRepository(claim_session).claim(
                job_id, now=stale_heartbeat
            )
            assert claim.claimed
            generation = claim.job.claim_generation
            claim_session.commit()

        # Move the heartbeat farther into the past while retaining the valid
        # claim generation, matching the repository's stale-timeout predicate.
        with postgres_session_factory() as heartbeat_session:
            assert JobRepository(heartbeat_session).touch_heartbeat(
                job_id,
                generation,
                now=stale_heartbeat,
            )
            heartbeat_session.commit()

        with postgres_session_factory() as recovery_session:
            recovered = JobRepository(recovery_session).recover_stale_running(
                timedelta(minutes=15), now=now
            )
            recovery_session.commit()

        assert recovered == 1
        with postgres_session_factory() as verify_session:
            persisted = verify_session.get(Job, job_id)
            assert persisted.status == "FAILED"
            assert persisted.recovery_count == 1
            assert persisted.last_recovered_at is not None
            assert persisted.last_recovered_at.astimezone(timezone.utc) == now
            assert persisted.error_code == "STALE_JOB_RECOVERED"
            assert persisted.error_message == "RUNNING job exceeded stale timeout"
    finally:
        if job_id is not None or report_id is not None:
            with postgres_session_factory() as cleanup_session:
                if job_id is not None:
                    job = cleanup_session.get(Job, job_id)
                    if job is not None:
                        cleanup_session.delete(job)
                if report_id is not None:
                    report = cleanup_session.get(Report, report_id)
                    if report is not None:
                        cleanup_session.delete(report)
                cleanup_session.commit()


def test_postgresql_recovery_fences_out_stale_worker(
    postgres_session_factory,
):
    """A recovered and reassigned job rejects every stale-owner update."""
    report_id = None
    job_id = None
    now = datetime.now(timezone.utc)

    try:
        with postgres_session_factory() as setup_session:
            report = Report(
                file_hash=uuid4().hex + uuid4().hex,
                filename="postgres-job-fencing-test.pdf",
                investor_ref=f"PG-JOB-FENCING-{uuid4().hex}",
            )
            setup_session.add(report)
            setup_session.flush()
            report_id = report.id
            job = JobRepository(setup_session).create(
                report.id,
                status="PENDING",
                idempotency_key=f"pg-job-fencing-{uuid4().hex}",
            )
            job_id = job.id
            setup_session.commit()

        with postgres_session_factory() as worker_a_session:
            worker_a_claim = JobRepository(worker_a_session).claim(
                job_id,
                now=now - timedelta(hours=1),
            )
            assert worker_a_claim.claimed
            worker_a_generation = worker_a_claim.job.claim_generation
            worker_a_session.commit()

        with postgres_session_factory() as recovery_session:
            recovered = JobRepository(recovery_session).recover_stale_running(
                timedelta(minutes=15),
                now=now,
            )
            assert recovered == 1
            recovery_session.commit()

        with postgres_session_factory() as worker_b_session:
            worker_b_claim = JobRepository(worker_b_session).claim(job_id, now=now)
            assert worker_b_claim.claimed
            worker_b_generation = worker_b_claim.job.claim_generation
            assert worker_b_generation > worker_a_generation
            worker_b_session.commit()

        with postgres_session_factory() as stale_worker_session:
            stale_repository = JobRepository(stale_worker_session)
            assert stale_repository.touch_heartbeat(
                job_id,
                worker_a_generation,
                now=now + timedelta(seconds=1),
            ) is False
            stale_finish = stale_repository.finish(
                job_id,
                worker_a_generation,
                status="COMPLETED",
                now=now + timedelta(seconds=2),
            )
            assert stale_finish.finished is False
            assert stale_finish.reason == "ownership_lost"
            stale_worker_session.commit()

        with postgres_session_factory() as verify_running_session:
            running_job = verify_running_session.get(Job, job_id)
            assert running_job.status == "RUNNING"
            assert running_job.claim_generation == worker_b_generation

        with postgres_session_factory() as worker_b_finish_session:
            worker_b_finish = JobRepository(worker_b_finish_session).finish(
                job_id,
                worker_b_generation,
                status="COMPLETED",
                now=now + timedelta(seconds=3),
            )
            assert worker_b_finish.finished is True
            worker_b_finish_session.commit()

        with postgres_session_factory() as verify_finished_session:
            finished_job = verify_finished_session.get(Job, job_id)
            assert finished_job.status == "COMPLETED"
            assert finished_job.claim_generation == worker_b_generation
    finally:
        if job_id is not None or report_id is not None:
            with postgres_session_factory() as cleanup_session:
                if job_id is not None:
                    job = cleanup_session.get(Job, job_id)
                    if job is not None:
                        cleanup_session.delete(job)
                if report_id is not None:
                    report = cleanup_session.get(Report, report_id)
                    if report is not None:
                        cleanup_session.delete(report)
                cleanup_session.commit()

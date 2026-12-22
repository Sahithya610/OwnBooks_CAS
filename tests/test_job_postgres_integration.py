"""PostgreSQL-only integration tests for persistent job operations.

Set POSTGRES_TEST_DATABASE_URL to a dedicated, migrated PostgreSQL test
database before running this module. This module never uses DATABASE_URL.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import logging
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.db.models import Holding, Job, Report, Result, Transaction
from app.db.session import settings
from app.db.persistence import PersistenceAdapter
from app.db.repositories.job import JobRepository
from app.db.repositories.result import ResultRepository
from app.services.database_job_store import DatabaseJobStore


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


def _persistence_report_values(label: str) -> dict[str, str]:
    return {
        "file_hash": uuid4().hex + uuid4().hex,
        "filename": f"{label}.pdf",
        "investor_ref": f"PG-PERSIST-{label}-{uuid4().hex}",
    }


def _valid_persistence_cas_data() -> dict:
    return {
        "statement_period": {"start": "2026-01-01", "end": "2026-06-30"},
        "schemes": [
            {
                "amc": "PostgreSQL Test AMC",
                "scheme_name": "Persistence Integration Fund",
                "scheme_code": "PG-1001",
                "isin": "INF000000001",
                "folio": "PG-TEST-FOLIO",
                "opening_units": 10.5,
                "closing_units": 12.5,
                "nav": 20.0,
                "valuation": 250.0,
                "transactions": [
                    {
                        "date": "15-02-2026",
                        "type": "Purchase",
                        "amount": 40.0,
                        "units": 2.0,
                        "nav": 20.0,
                    }
                ],
            }
        ],
    }


def _cleanup_persistence_report(session_factory, investor_ref: str) -> None:
    """Delete only the report snapshot identified by this test's unique ref."""
    with session_factory() as cleanup_session:
        reports = cleanup_session.scalars(
            select(Report).where(Report.investor_ref == investor_ref)
        ).all()
        for report in reports:
            cleanup_session.delete(report)
        if reports:
            cleanup_session.commit()


def _claim_database_job_store_job(session_factory, label: str):
    report_values = _persistence_report_values(label)
    store = DatabaseJobStore(session_factory)
    claimed, disposition = store.claim(
        f"pg-claimed-terminal-{uuid4().hex}",
        report_values=report_values,
    )
    assert disposition == "claimed"
    store.mark_running(claimed["job_id"])
    return store, claimed, report_values["investor_ref"]


def _claimed_processing_result(*, valid: bool) -> dict:
    return {
        "is_valid": valid,
        "cas_data": _valid_persistence_cas_data(),
        "errors": [] if valid else ["controlled validation failure"],
        "matching_result": {"matched_count": 1 if valid else 0, "unmatched_count": 0},
    }


def _claimed_processing_counts(*, valid: bool = True) -> dict[str, int]:
    return {
        "holdings_processed": 1,
        "transactions_processed": 1,
        "matched_holdings": 1 if valid else 0,
        "unmatched_holdings": 0,
    }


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


def test_postgresql_database_job_store_claimed_completion_persists_related_records(
    postgres_session_factory,
):
    """The batch-facing store commits one claimed result and its CAS rows."""
    store, claimed, investor_ref = _claim_database_job_store_job(
        postgres_session_factory, "claimed-completion"
    )

    try:
        completed = store.complete(
            claimed["job_id"],
            _claimed_processing_result(valid=True),
            _claimed_processing_counts(),
            0.25,
        )

        assert completed["status"] == "COMPLETED"
        with postgres_session_factory() as verify_session:
            job = verify_session.get(Job, UUID(claimed["job_id"]))
            assert job is not None
            report = verify_session.get(Report, job.report_id)
            assert report is not None
            assert str(job.report_id) == claimed["report_id"]
            assert job.status == "COMPLETED"
            assert job.result is not None
            assert job.result.job_id == job.id
            holdings = verify_session.scalars(
                select(Holding).where(Holding.report_id == report.id)
            ).all()
            assert len(holdings) == 1
            assert holdings[0].report_id == job.report_id
            transactions = verify_session.scalars(
                select(Transaction).where(Transaction.holding_id == holdings[0].id)
            ).all()
            assert len(transactions) == 1
            assert transactions[0].holding_id == holdings[0].id
            assert verify_session.scalar(
                select(func.count(Result.id)).where(Result.job_id == job.id)
            ) == 1
    finally:
        _cleanup_persistence_report(postgres_session_factory, investor_ref)


def test_postgresql_database_job_store_claimed_failure_persists_result_and_status(
    postgres_session_factory,
):
    """A claimed validation failure stores its result and FAILED state together."""
    store, claimed, investor_ref = _claim_database_job_store_job(
        postgres_session_factory, "claimed-failure"
    )

    try:
        failed = store.fail(
            claimed["job_id"],
            _claimed_processing_counts(valid=False),
            0.15,
            result=_claimed_processing_result(valid=False),
            error_code="invalid_cas",
            error_message="Controlled validation failure",
        )

        assert failed["status"] == "FAILED"
        with postgres_session_factory() as verify_session:
            job = verify_session.get(Job, UUID(claimed["job_id"]))
            assert job is not None
            assert job.status == "FAILED"
            assert job.report_id == UUID(claimed["report_id"])
            assert job.error_code == "invalid_cas"
            assert job.result is not None
            assert job.result.job_id == job.id
            assert job.result.result_json["is_valid"] is False
            assert verify_session.scalar(
                select(func.count(Holding.id)).where(Holding.report_id == job.report_id)
            ) == 0
            assert verify_session.scalar(
                select(func.count(Transaction.id))
                .join(Holding, Transaction.holding_id == Holding.id)
                .where(Holding.report_id == job.report_id)
            ) == 0
    finally:
        _cleanup_persistence_report(postgres_session_factory, investor_ref)


def test_postgresql_claimed_completion_rolls_back_when_result_insert_fails(
    postgres_session_factory, monkeypatch,
):
    """Late result insertion failure rolls back flushed holdings and transactions."""
    store, claimed, investor_ref = _claim_database_job_store_job(
        postgres_session_factory, "claimed-result-rollback"
    )

    def fail_result_insert(*args, **kwargs):
        raise RuntimeError("controlled PostgreSQL result insert failure")

    record_failure = PersistenceAdapter.persist_claimed_failure
    rollback_states = []

    def observe_rollback(adapter, **kwargs):
        with postgres_session_factory() as session:
            job = session.get(Job, kwargs["job_id"])
            rollback_states.append((job.status, job.claim_generation))
        return record_failure(adapter, **kwargs)

    monkeypatch.setattr(PersistenceAdapter, "persist_claimed_failure", observe_rollback)
    try:
        monkeypatch.setattr(ResultRepository, "create", fail_result_insert)
        with pytest.raises(RuntimeError, match="controlled PostgreSQL result insert failure"):
            store.complete(
                claimed["job_id"],
                _claimed_processing_result(valid=True),
                _claimed_processing_counts(),
                0.3,
            )

        with postgres_session_factory() as verify_session:
            job = verify_session.get(Job, UUID(claimed["job_id"]))
            assert job is not None
            assert rollback_states == [("RUNNING", claimed["claim_generation"])]
            assert job.status == "FAILED"
            assert job.error_code == "PERSISTENCE_FAILED"
            assert job.claim_generation == claimed["claim_generation"]
            assert job.result is None
            assert verify_session.scalar(
                select(func.count(Holding.id)).where(Holding.report_id == job.report_id)
            ) == 0
            assert verify_session.scalar(
                select(func.count(Transaction.id))
                .join(Holding, Transaction.holding_id == Holding.id)
                .where(Holding.report_id == job.report_id)
            ) == 0
            assert verify_session.scalar(
                select(func.count(Result.id)).where(Result.job_id == job.id)
            ) == 0

        retry, disposition = store.claim(claimed["idempotency_key"])
        assert disposition == "claimed"
        assert retry["report_id"] == claimed["report_id"]
        assert retry["claim_generation"] > claimed["claim_generation"]
    finally:
        _cleanup_persistence_report(postgres_session_factory, investor_ref)


def test_postgresql_stale_claim_generation_cannot_persist_claimed_completion(
    postgres_session_factory,
):
    """Recovery and reassignment fence the original DatabaseJobStore worker."""
    old_store, claimed, investor_ref = _claim_database_job_store_job(
        postgres_session_factory, "claimed-stale-worker"
    )
    job_id = UUID(claimed["job_id"])
    now = datetime.now(timezone.utc) + timedelta(hours=2)

    try:
        with postgres_session_factory() as recovery_session:
            recovered = JobRepository(recovery_session).recover_stale_running(
                timedelta(hours=1), now=now
            )
            assert recovered == 1
            recovery_session.commit()

        replacement_store = DatabaseJobStore(postgres_session_factory)
        replacement, disposition = replacement_store.claim(
            claimed["idempotency_key"]
        )
        assert disposition == "claimed"
        assert replacement["claim_generation"] > claimed["claim_generation"]
        replacement_store.mark_running(replacement["job_id"])

        with pytest.raises(RuntimeError, match="claim is no longer owned"):
            old_store.complete(
                claimed["job_id"],
                _claimed_processing_result(valid=True),
                _claimed_processing_counts(),
                0.3,
            )

        with postgres_session_factory() as verify_session:
            job = verify_session.get(Job, job_id)
            assert job.status == "RUNNING"
            assert job.claim_generation == replacement["claim_generation"]
            assert job.result is None
            assert verify_session.scalar(
                select(func.count(Holding.id)).where(Holding.report_id == job.report_id)
            ) == 0
            assert verify_session.scalar(
                select(func.count(Transaction.id))
                .join(Holding, Transaction.holding_id == Holding.id)
                .where(Holding.report_id == job.report_id)
            ) == 0
    finally:
        _cleanup_persistence_report(postgres_session_factory, investor_ref)


def test_postgresql_concurrent_claimed_completion_persists_only_one_snapshot(
    postgres_session_factory,
):
    """Concurrent finalizers cannot leave duplicate report output records."""
    store, claimed, investor_ref = _claim_database_job_store_job(
        postgres_session_factory, "claimed-concurrent-completion"
    )
    barrier = Barrier(2)

    def finish_once():
        barrier.wait(timeout=10)
        try:
            store.complete(
                claimed["job_id"],
                _claimed_processing_result(valid=True),
                _claimed_processing_counts(),
                0.3,
            )
            return "completed"
        except (IntegrityError, RuntimeError, ValueError):
            return "rejected"

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(lambda _: finish_once(), range(2)))

        assert outcomes.count("completed") == 1
        assert outcomes.count("rejected") == 1
        with postgres_session_factory() as verify_session:
            job = verify_session.get(Job, UUID(claimed["job_id"]))
            assert job.status == "COMPLETED"
            assert verify_session.scalar(
                select(func.count(Holding.id)).where(Holding.report_id == job.report_id)
            ) == 1
            assert verify_session.scalar(
                select(func.count(Transaction.id))
                .join(Holding, Transaction.holding_id == Holding.id)
                .where(Holding.report_id == job.report_id)
            ) == 1
            assert verify_session.scalar(
                select(func.count(Result.id)).where(Result.job_id == job.id)
            ) == 1
    finally:
        _cleanup_persistence_report(postgres_session_factory, investor_ref)


def test_postgresql_persistence_adapter_commits_complete_snapshot(
    postgres_session_factory,
):
    """Top-level adapter persistence is committed and visible to another session."""
    report_values = _persistence_report_values("adapter-success")
    investor_ref = report_values["investor_ref"]
    report_id = None

    try:
        with postgres_session_factory() as writer_session:
            persisted = PersistenceAdapter(writer_session).persist_processing(
                report_values=report_values,
                cas_data=_valid_persistence_cas_data(),
                processing_result={"status": "ok", "score": 1.25},
            )
            report_id = persisted.report.id
            assert writer_session.in_transaction() is False

        with postgres_session_factory() as reader_session:
            report = reader_session.get(Report, report_id)
            assert report is not None
            jobs = reader_session.scalars(
                select(Job).where(Job.report_id == report_id)
            ).all()
            holdings = reader_session.scalars(
                select(Holding).where(Holding.report_id == report_id)
            ).all()
            transactions = reader_session.scalars(
                select(Transaction)
                .join(Holding, Transaction.holding_id == Holding.id)
                .where(Holding.report_id == report_id)
            ).all()
            results = reader_session.scalars(
                select(Result).join(Job, Result.job_id == Job.id)
                .where(Job.report_id == report_id)
            ).all()

            assert len(jobs) == 1
            assert jobs[0].status == "COMPLETED"
            assert len(holdings) == 1
            assert holdings[0].opening_units == Decimal("10.500000")
            assert holdings[0].closing_units == Decimal("12.500000")
            assert len(transactions) == 1
            assert len(results) == 1
            assert results[0].result_json == {"status": "ok", "score": 1.25}
    finally:
        _cleanup_persistence_report(postgres_session_factory, investor_ref)


def test_postgresql_persistence_adapter_rolls_back_after_flushed_records(
    postgres_session_factory,
):
    """A mapping failure after the first holding flush leaves no partial snapshot."""
    report_values = _persistence_report_values("adapter-rollback")
    investor_ref = report_values["investor_ref"]
    invalid_data = _valid_persistence_cas_data()
    invalid_data["schemes"].append(
        {
            "amc": None,
            "scheme_name": "Invalid Scheme After First Flush",
            "transactions": [],
        }
    )

    try:
        with postgres_session_factory() as writer_session:
            with pytest.raises(ValueError, match="requires scheme_name and amc"):
                PersistenceAdapter(writer_session).persist_processing(
                    report_values=report_values,
                    cas_data=invalid_data,
                    processing_result={"status": "must roll back"},
                )

        with postgres_session_factory() as verify_session:
            report_ids = list(
                verify_session.scalars(
                    select(Report.id).where(Report.investor_ref == investor_ref)
                )
            )
            assert report_ids == []
            assert verify_session.scalar(
                select(func.count(Job.id))
                .join(Report, Job.report_id == Report.id)
                .where(Report.investor_ref == investor_ref)
            ) == 0
            assert verify_session.scalar(
                select(func.count(Holding.id))
                .join(Report, Holding.report_id == Report.id)
                .where(Report.investor_ref == investor_ref)
            ) == 0
            assert verify_session.scalar(
                select(func.count(Transaction.id))
                .join(Holding, Transaction.holding_id == Holding.id)
                .join(Report, Holding.report_id == Report.id)
                .where(Report.investor_ref == investor_ref)
            ) == 0
            assert verify_session.scalar(
                select(func.count(Result.id))
                .join(Job, Result.job_id == Job.id)
                .join(Report, Job.report_id == Report.id)
                .where(Report.investor_ref == investor_ref)
            ) == 0
    finally:
        _cleanup_persistence_report(postgres_session_factory, investor_ref)


def test_postgresql_persistence_adapter_preserves_caller_transaction(
    postgres_session_factory,
):
    """Adapter savepoint completion does not commit its caller's transaction."""
    report_values = _persistence_report_values("adapter-caller-rollback")
    investor_ref = report_values["investor_ref"]

    try:
        with postgres_session_factory() as caller_session:
            outer_transaction = caller_session.begin()
            try:
                persisted = PersistenceAdapter(caller_session).persist_processing(
                    report_values=report_values,
                    cas_data=_valid_persistence_cas_data(),
                    processing_result={"status": "outer transaction"},
                )

                assert caller_session.in_transaction()
                assert outer_transaction.is_active
                assert caller_session.get(Report, persisted.report.id) is not None

                # The adapter's savepoint is complete, but its rows remain
                # private to the outer transaction and are removed on rollback.
                with postgres_session_factory() as observer_session:
                    assert observer_session.scalar(
                        select(func.count(Report.id)).where(
                            Report.investor_ref == investor_ref
                        )
                    ) == 0
                outer_transaction.rollback()
            finally:
                if outer_transaction.is_active:
                    outer_transaction.rollback()

        with postgres_session_factory() as verify_session:
            assert verify_session.scalar(
                select(func.count(Report.id)).where(
                    Report.investor_ref == investor_ref
                )
            ) == 0
            assert verify_session.scalar(
                select(func.count(Job.id))
                .join(Report, Job.report_id == Report.id)
                .where(Report.investor_ref == investor_ref)
            ) == 0
            assert verify_session.scalar(
                select(func.count(Holding.id))
                .join(Report, Holding.report_id == Report.id)
                .where(Report.investor_ref == investor_ref)
            ) == 0
            assert verify_session.scalar(
                select(func.count(Transaction.id))
                .join(Holding, Transaction.holding_id == Holding.id)
                .join(Report, Holding.report_id == Report.id)
                .where(Report.investor_ref == investor_ref)
            ) == 0
            assert verify_session.scalar(
                select(func.count(Result.id))
                .join(Job, Result.job_id == Job.id)
                .join(Report, Job.report_id == Report.id)
                .where(Report.investor_ref == investor_ref)
            ) == 0
    finally:
        _cleanup_persistence_report(postgres_session_factory, investor_ref)


def test_postgresql_job_migration_preserves_legacy_data_in_isolated_schema(
    monkeypatch,
):
    """Migrate a disposable schema in a dedicated test database.

    Set POSTGRES_MIGRATION_TEST_DATABASE_URL to a dedicated PostgreSQL
    database whose name starts with ``ownbooks_migration_test``. The test
    creates a random schema, upgrades it, and drops only that schema in the
    ``finally`` block. It never uses POSTGRES_TEST_DATABASE_URL.
    """
    database_url = os.environ.get("POSTGRES_MIGRATION_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip(
            "POSTGRES_MIGRATION_TEST_DATABASE_URL must name a disposable PostgreSQL test database"
        )

    url = make_url(database_url)
    if url.get_backend_name() != "postgresql":
        pytest.fail("POSTGRES_MIGRATION_TEST_DATABASE_URL must point to PostgreSQL")
    if not url.database or not url.database.casefold().startswith(
        "ownbooks_migration_test"
    ):
        pytest.fail(
            "Migration tests require a dedicated database named ownbooks_migration_test*"
        )
    if url.database.casefold() == "ownbooks_job_test":
        pytest.fail("Refusing to run migrations against ownbooks_job_test")

    schema_name = f"job_migration_test_{uuid4().hex}"
    admin_engine = create_engine(database_url, pool_pre_ping=True)
    scoped_engine = None
    logger_disabled_states = {
        logger: logger.disabled
        for logger in logging.Logger.manager.loggerDict.values()
        if isinstance(logger, logging.Logger)
    }
    try:
        with admin_engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema_name}"'))

        query = dict(url.query)
        query["options"] = f"-csearch_path={schema_name}"
        scoped_url = url.set(query=query)
        scoped_url_text = scoped_url.render_as_string(hide_password=False)
        monkeypatch.setattr(settings, "DATABASE_URL", scoped_url_text)
        scoped_engine = create_engine(scoped_url_text, pool_pre_ping=True)

        project_root = Path(__file__).resolve().parents[1]
        alembic_config = Config(str(project_root / "alembic.ini"))

        # Build the exact preceding schema through the normal Alembic chain.
        command.upgrade(alembic_config, "7f4c2d9a1b60")

        report_id = uuid4()
        status_job_ids = {
            status: uuid4()
            for status in ("QUEUED", "RUNNING", "COMPLETED", "PARTIAL", "FAILED")
        }
        result_id = uuid4()
        with scoped_engine.begin() as connection:
            legacy_metadata = sa.MetaData()
            legacy_metadata.reflect(
                bind=connection,
                only=("reports", "jobs", "results"),
            )
            reports = legacy_metadata.tables["reports"]
            jobs = legacy_metadata.tables["jobs"]
            results = legacy_metadata.tables["results"]

            connection.execute(
                reports.insert().values(
                    id=report_id,
                    file_hash=uuid4().hex + uuid4().hex,
                    filename="legacy-before-job-migration.pdf",
                    investor_ref=f"PG-MIGRATION-{uuid4().hex}",
                    status="RECEIVED",
                )
            )
            for attempt, (status, job_id) in enumerate(status_job_ids.items()):
                connection.execute(
                    jobs.insert().values(
                        id=job_id,
                        report_id=report_id,
                        status=status,
                        attempts=attempt,
                        error_code=None,
                        error_message=None,
                    )
                )
            connection.execute(
                results.insert().values(
                    id=result_id,
                    job_id=status_job_ids["COMPLETED"],
                    schema_version="1.0",
                    result_json={"legacy": True, "preserve": "result"},
                    created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
                )
            )

        command.upgrade(alembic_config, "head")

        with scoped_engine.connect() as connection:
            inspector = sa.inspect(connection)
            job_columns = {
                column["name"]: column
                for column in inspector.get_columns("jobs", schema=schema_name)
            }
            expected_columns = {
                "idempotency_key",
                "created_at",
                "duration_seconds",
                "heartbeat_at",
                "items_total",
                "items_processed",
                "items_failed",
                "recovery_count",
                "last_recovered_at",
                "claim_generation",
            }
            assert expected_columns <= job_columns.keys()

            unique_names = {
                constraint["name"]
                for constraint in inspector.get_unique_constraints(
                    "jobs", schema=schema_name
                )
            }
            check_names = {
                constraint["name"]
                for constraint in inspector.get_check_constraints(
                    "jobs", schema=schema_name
                )
            }
            assert "uq_jobs_idempotency_key" in unique_names
            assert "check_job_status" in check_names
            assert "check_job_counts_nonnegative" in check_names

            migrated_metadata = sa.MetaData()
            migrated_jobs = sa.Table(
                "jobs", migrated_metadata, schema=schema_name, autoload_with=connection
            )
            migrated_results = sa.Table(
                "results", migrated_metadata, schema=schema_name, autoload_with=connection
            )
            migrated_report = connection.execute(
                sa.select(migrated_jobs).where(
                    migrated_jobs.c.id == status_job_ids["QUEUED"]
                )
            ).mappings().one()
            assert migrated_report["report_id"] == report_id
            assert migrated_report["idempotency_key"] is None
            assert migrated_report["created_at"] is not None
            assert migrated_report["duration_seconds"] is None
            assert migrated_report["heartbeat_at"] is None
            assert migrated_report["items_total"] == 0
            assert migrated_report["items_processed"] == 0
            assert migrated_report["items_failed"] == 0
            assert migrated_report["recovery_count"] == 0
            assert migrated_report["last_recovered_at"] is None
            assert migrated_report["claim_generation"] == 0

            migrated_statuses = {
                row["status"]
                for row in connection.execute(
                    sa.select(migrated_jobs.c.status).where(
                        migrated_jobs.c.report_id == report_id
                    )
                ).mappings()
            }
            assert migrated_statuses == set(status_job_ids)

            preserved_result = connection.execute(
                sa.select(migrated_results).where(migrated_results.c.id == result_id)
            ).mappings().one()
            assert preserved_result["job_id"] == status_job_ids["COMPLETED"]
            assert preserved_result["result_json"] == {
                "legacy": True,
                "preserve": "result",
            }
            assert MigrationContext.configure(connection).get_current_revision() == (
                "3b6a1df9c42e"
            )
    finally:
        for logger, was_disabled in logger_disabled_states.items():
            logger.disabled = was_disabled
        if scoped_engine is not None:
            scoped_engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        admin_engine.dispose()

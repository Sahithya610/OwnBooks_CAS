"""Focused adapter tests isolated from the configured application database."""

import hashlib
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.changes.service import HistoricalComparisonService
from app.db.models import Holding, Job, Report, Result, Transaction
from app.db.repositories.job import JobFinishResult
from app.db.repositories.result import ResultRepository
from app.db.session import Base
from app.db.repositories import JobRepository
from app.services.database_job_store import DatabaseJobStore


@pytest.fixture
def database_job_store_session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'database-job-store.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _report_values(label):
    return {
        "file_hash": f"{label[:32]:<32}".replace(" ", "a") + "b" * 32,
        "filename": f"{label}.pdf",
        # Test value only. Production callers must supply an approved opaque ref.
        "investor_ref": f"INV-{label}",
    }


def _insert_report(session, label):
    report = Report(
        file_hash=f"{label[:32]:<32}".replace(" ", "a") + "b" * 32,
        filename=f"{label}.pdf",
        investor_ref=f"INV-{label}",
    )
    session.add(report)
    session.flush()
    return report


def _processing_result(*, valid=True):
    return {
        "is_valid": valid,
        "cas_data": {
            "statement_period": {"start": "2026-01-01", "end": "2026-06-30"},
            "schemes": [
                {
                    "amc": "Example AMC",
                    "scheme_name": "Example Fund",
                    "scheme_code": "1001",
                    "isin": "INF000000001",
                    "folio": "FOL-1",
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
        },
    }


def _processing_counts():
    return {
        "holdings_processed": 1,
        "transactions_processed": 1,
        "matched_holdings": 1,
        "unmatched_holdings": 0,
    }


def test_new_submission_creates_and_commits_report_and_atomic_claim(
    database_job_store_session_factory,
):
    store = DatabaseJobStore(database_job_store_session_factory)
    job, disposition = store.claim(
        "new-adapter-key",
        report_values=_report_values("new-adapter"),
    )

    assert disposition == "claimed"
    assert job["status"] == "PENDING"
    assert job["database_status"] == "RUNNING"
    assert job["attempts"] == 1
    assert job["claim_generation"] == 1
    assert job["report_id"]

    running = store.mark_running(job["job_id"])
    assert running["status"] == "RUNNING"
    assert running["claim_generation"] == 1

    # A separate session sees the claim already committed before processing.
    with database_job_store_session_factory() as verify_session:
        persisted = verify_session.get(Job, UUID(job["job_id"]))
        report = verify_session.get(Report, UUID(job["report_id"]))
        assert persisted.status == "RUNNING"
        assert persisted.report_id == report.id
        assert persisted.attempts == 1
        assert persisted.claim_generation == 1


def test_duplicate_key_reuses_existing_report_and_job_across_store_sessions(
    database_job_store_session_factory,
):
    first_store = DatabaseJobStore(database_job_store_session_factory)
    second_store = DatabaseJobStore(database_job_store_session_factory)

    first, first_disposition = first_store.claim(
        "same-adapter-key",
        report_values=_report_values("first-adapter-report"),
    )
    duplicate, duplicate_disposition = second_store.claim(
        "same-adapter-key",
        report_values=_report_values("must-not-be-created"),
    )

    assert first_disposition == "claimed"
    assert duplicate_disposition == "running"
    assert duplicate["job_id"] == first["job_id"]
    assert duplicate["report_id"] == first["report_id"]

    with database_job_store_session_factory() as verify_session:
        assert verify_session.scalar(select(func.count(Job.id))) == 1
        assert verify_session.scalar(select(func.count(Report.id))) == 1


def test_existing_completed_job_and_result_are_reused_without_reclaim(
    database_job_store_session_factory,
):
    with database_job_store_session_factory() as setup_session:
        report = _insert_report(setup_session, "completed-adapter")
        job = Job(
            report_id=report.id,
            status="COMPLETED",
            attempts=2,
            idempotency_key="completed-adapter-key",
        )
        job.result = Result(
            schema_version="1.0",
            result_json={"is_valid": True, "persisted": True},
        )
        setup_session.add(job)
        setup_session.commit()
        job_id = job.id

    response, disposition = DatabaseJobStore(
        database_job_store_session_factory
    ).claim("completed-adapter-key")

    assert disposition == "completed"
    assert response["job_id"] == str(job_id)
    assert response["result"] == {"is_valid": True, "persisted": True}
    assert response["attempts"] == 2

    with database_job_store_session_factory() as verify_session:
        persisted = verify_session.get(Job, job_id)
        assert persisted.status == "COMPLETED"
        assert persisted.attempts == 2
        assert persisted.claim_generation == 0


def test_existing_running_job_is_reported_without_a_second_claim(
    database_job_store_session_factory,
):
    started_at = datetime.now(timezone.utc)
    with database_job_store_session_factory() as setup_session:
        report = _insert_report(setup_session, "running-adapter")
        job = Job(
            report_id=report.id,
            status="RUNNING",
            attempts=1,
            claim_generation=3,
            started_at=started_at,
            heartbeat_at=started_at,
            idempotency_key="running-adapter-key",
        )
        setup_session.add(job)
        setup_session.commit()
        job_id = job.id

    response, disposition = DatabaseJobStore(
        database_job_store_session_factory
    ).claim("running-adapter-key")

    assert disposition == "running"
    assert response["job_id"] == str(job_id)
    assert response["claim_generation"] == 3

    with database_job_store_session_factory() as verify_session:
        persisted = verify_session.get(Job, job_id)
        assert persisted.status == "RUNNING"
        assert persisted.attempts == 1
        assert persisted.claim_generation == 3


def test_failed_job_without_result_is_retried_with_new_generation(
    database_job_store_session_factory,
):
    with database_job_store_session_factory() as setup_session:
        report = _insert_report(setup_session, "failed-retry-adapter")
        job = Job(
            report_id=report.id,
            status="FAILED",
            attempts=4,
            claim_generation=7,
            idempotency_key="failed-retry-adapter-key",
        )
        setup_session.add(job)
        setup_session.commit()
        job_id = job.id

    store = DatabaseJobStore(database_job_store_session_factory)
    response, disposition = store.claim("failed-retry-adapter-key")

    assert disposition == "claimed"
    assert response["job_id"] == str(job_id)
    assert response["attempts"] == 5
    assert response["claim_generation"] == 8
    assert store.mark_running(response["job_id"])["claim_generation"] == 8

    with database_job_store_session_factory() as verify_session:
        persisted = verify_session.get(Job, job_id)
        assert persisted.status == "RUNNING"
        assert persisted.attempts == 5
        assert persisted.claim_generation == 8


def test_failed_job_with_result_is_not_claimable(
    database_job_store_session_factory,
):
    with database_job_store_session_factory() as setup_session:
        report = _insert_report(setup_session, "failed-result-adapter")
        job = Job(
            report_id=report.id,
            status="FAILED",
            attempts=2,
            idempotency_key="failed-result-adapter-key",
        )
        job.result = Result(
            schema_version="1.0",
            result_json={"is_valid": False},
        )
        setup_session.add(job)
        setup_session.commit()
        job_id = job.id

    response, disposition = DatabaseJobStore(
        database_job_store_session_factory
    ).claim("failed-result-adapter-key")

    assert disposition == "not_claimable"
    assert response["job_id"] == str(job_id)

    with database_job_store_session_factory() as verify_session:
        persisted = verify_session.get(Job, job_id)
        assert persisted.status == "FAILED"
        assert persisted.attempts == 2
        assert persisted.result is not None


def test_report_reference_is_required_and_raw_pan_is_not_accepted(
    database_job_store_session_factory,
):
    store = DatabaseJobStore(database_job_store_session_factory)
    with pytest.raises(ValueError, match="report_values are required"):
        store.claim("missing-report-values")

    with pytest.raises(ValueError, match="Raw PAN values cannot be stored"):
        store.claim(
            "pan-field-is-rejected",
            report_values={
                "filename": "unsafe.pdf",
                "file_hash": "c" * 64,
                "investor_ref": "ABCDE1234F",
            },
        )


def test_complete_persists_existing_report_job_result_holdings_and_transactions(
    database_job_store_session_factory,
):
    store = DatabaseJobStore(database_job_store_session_factory)
    claimed, _ = store.claim(
        "complete-adapter-key", report_values=_report_values("complete-adapter")
    )
    store.mark_running(claimed["job_id"])

    response = store.complete(
        claimed["job_id"], _processing_result(), _processing_counts(), 1.25
    )

    assert response["status"] == "COMPLETED"
    assert response["processing_counts"] == _processing_counts()
    assert response["database_processing_counts"] == {
        "items_total": 1,
        "items_processed": 1,
        "items_failed": 0,
    }
    assert response["result"]["is_valid"] is True
    with database_job_store_session_factory() as verify_session:
        job = verify_session.get(Job, UUID(claimed["job_id"]))
        assert str(job.report_id) == claimed["report_id"]
        assert job.status == "COMPLETED"
        assert job.result.job_id == job.id
        assert job.result.id == verify_session.scalar(select(Result.id))
        assert job.result.result_json["_job_metadata"] == {
            "processing_counts": _processing_counts(),
            "reported_duration_seconds": 1.25,
        }
        assert len(job.report.holdings) == 1
        assert len(job.report.holdings[0].transactions) == 1
        holding = job.report.holdings[0]
        assert holding.report_id == job.report_id
        assert holding.transactions[0].holding_id == holding.id
        assert job.result.job_id == job.id
        assert verify_session.scalar(select(func.count(Job.id))) == 1
        assert verify_session.scalar(select(func.count(Report.id))) == 1
        assert verify_session.scalar(select(func.count(Result.id))) == 1
        assert verify_session.scalar(select(func.count(Holding.id))) == 1
        assert verify_session.scalar(select(func.count(Transaction.id))) == 1


def test_complete_persists_historical_changes_with_current_records_atomically(
    database_job_store_session_factory,
):
    investor_ref = "INV-historical-current"
    with database_job_store_session_factory() as session:
        previous_report = Report(
            file_hash="d" * 64,
            filename="previous.pdf",
            investor_ref=investor_ref,
            received_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        session.add(previous_report)
        session.flush()
        previous_job = Job(
            report_id=previous_report.id,
            status="COMPLETED",
            finished_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        session.add(previous_job)
        session.flush()
        session.add(Result(
            job_id=previous_job.id,
            result_json={
                "is_complete": True,
                "cas_data": {"statement_period": {"end": "2026-05-31"}},
            },
        ))
        session.add(Holding(
            report_id=previous_report.id,
            amc="Example AMC",
            scheme_name="Example Fund",
            isin="INF000000001",
            folio_hash=hashlib.sha256(b"FOL-1").hexdigest(),
            closing_units=Decimal("10.000000"),
            closing_nav=Decimal("19.000000"),
            valuation=Decimal("190.00"),
            as_of_date=date(2026, 5, 31),
        ))
        previous_report_id = str(previous_report.id)
        session.commit()

    store = DatabaseJobStore(database_job_store_session_factory)
    claimed, _ = store.claim(
        "history-with-previous-key",
        report_values=_report_values("historical-current"),
    )
    store.mark_running(claimed["job_id"])
    processing_result = _processing_result()
    processing_result["is_complete"] = True

    response = store.complete(
        claimed["job_id"], processing_result, _processing_counts(), 0.5
    )

    history = response["result"]["historical_changes"]
    assert history["status"] == "COMPARED"
    assert history["previous_report_id"] == previous_report_id
    assert "UNITS_INCREASED" in {row["change_type"] for row in history["changes"]}
    with database_job_store_session_factory() as verify_session:
        current_job = verify_session.get(Job, UUID(claimed["job_id"]))
        assert current_job.status == "COMPLETED"
        assert current_job.result.result_json["historical_changes"] == history
        assert current_job.report.investor_ref == investor_ref
        assert verify_session.scalar(select(func.count(Holding.id))) == 2
        assert verify_session.scalar(select(func.count(Transaction.id))) == 1
        assert verify_session.scalar(select(func.count(Result.id))) == 2


def test_first_completed_report_is_marked_as_first_snapshot(
    database_job_store_session_factory,
):
    store = DatabaseJobStore(database_job_store_session_factory)
    claimed, _ = store.claim(
        "first-history-snapshot-key",
        report_values=_report_values("first-history-snapshot"),
    )
    store.mark_running(claimed["job_id"])
    processing_result = _processing_result()
    processing_result["is_complete"] = True

    response = store.complete(
        claimed["job_id"], processing_result, _processing_counts(), 0.1
    )

    history = response["result"]["historical_changes"]
    assert history["status"] == "FIRST_REPORT"
    assert history["current_report_id"] == claimed["report_id"]
    assert history["previous_report_id"] is None
    assert history["changes"] == []


def test_other_investor_history_is_not_used_for_first_report(
    database_job_store_session_factory,
):
    with database_job_store_session_factory() as session:
        other_report = Report(
            file_hash="f" * 64,
            filename="other-investor.pdf",
            investor_ref="INV-other-history",
            received_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        session.add(other_report)
        session.flush()
        other_job = Job(report_id=other_report.id, status="COMPLETED")
        session.add(other_job)
        session.flush()
        session.add(Result(
            job_id=other_job.id,
            result_json={"is_complete": True},
        ))
        session.commit()

    store = DatabaseJobStore(database_job_store_session_factory)
    claimed, _ = store.claim(
        "investor-isolated-history-key",
        report_values=_report_values("investor-isolated-history"),
    )
    store.mark_running(claimed["job_id"])
    processing_result = _processing_result()
    processing_result["is_complete"] = True

    response = store.complete(
        claimed["job_id"], processing_result, _processing_counts(), 0.1
    )

    history = response["result"]["historical_changes"]
    assert history["status"] == "FIRST_REPORT"
    assert history["previous_report_id"] is None


def test_historical_comparison_failure_rolls_back_all_completion_writes(
    database_job_store_session_factory, monkeypatch
):
    store = DatabaseJobStore(database_job_store_session_factory)
    claimed, _ = store.claim(
        "historical-failure-rollback-key",
        report_values=_report_values("historical-failure-rollback"),
    )
    store.mark_running(claimed["job_id"])

    def fail_comparison(*args, **kwargs):
        raise RuntimeError("controlled historical comparison failure")

    monkeypatch.setattr(HistoricalComparisonService, "compare_report", fail_comparison)
    with pytest.raises(RuntimeError, match="controlled historical comparison failure"):
        store.complete(
            claimed["job_id"], _processing_result(), _processing_counts(), 0.1
        )

    with database_job_store_session_factory() as verify_session:
        job = verify_session.get(Job, UUID(claimed["job_id"]))
        assert job.status == "FAILED"
        assert job.error_code == "PERSISTENCE_FAILED"
        assert job.result is None
        assert verify_session.scalar(select(func.count(Holding.id))) == 0
        assert verify_session.scalar(select(func.count(Transaction.id))) == 0
        assert verify_session.scalar(select(func.count(Result.id))) == 0


def test_fail_persists_error_and_optional_validation_result(
    database_job_store_session_factory,
):
    store = DatabaseJobStore(database_job_store_session_factory)
    claimed, _ = store.claim(
        "failed-validation-key", report_values=_report_values("failed-validation")
    )
    store.mark_running(claimed["job_id"])

    response = store.fail(
        claimed["job_id"],
        {**_processing_counts(), "matched_holdings": 0, "unmatched_holdings": 0},
        0.75,
        result=_processing_result(valid=False),
        error_code="invalid_cas",
        error_message="CAS validation failed",
    )

    assert response["status"] == "FAILED"
    assert response["result"]["is_valid"] is False
    assert response["processing_counts"]["transactions_processed"] == 1
    with database_job_store_session_factory() as verify_session:
        job = verify_session.get(Job, UUID(claimed["job_id"]))
        assert job.status == "FAILED"
        assert job.error_code == "invalid_cas"
        assert job.error_message == "CAS validation failed"
        assert job.result is not None
        assert job.items_total == 1
        assert job.items_processed == 0
        assert job.items_failed == 1
        assert verify_session.scalar(select(func.count(Holding.id))) == 0

    retried, disposition = DatabaseJobStore(
        database_job_store_session_factory
    ).claim("failed-validation-key")
    assert disposition == "not_claimable"
    assert retried["job_id"] == claimed["job_id"]


def test_failed_without_result_remains_retryable(database_job_store_session_factory):
    store = DatabaseJobStore(database_job_store_session_factory)
    claimed, _ = store.claim(
        "failed-no-result-key", report_values=_report_values("failed-no-result")
    )
    store.mark_running(claimed["job_id"])
    failed = store.fail(
        claimed["job_id"], _processing_counts(), 0.5,
        error_code="io_error", error_message="Temporary failure",
    )
    assert failed["status"] == "FAILED"
    assert failed["result"] is None

    retry_store = DatabaseJobStore(database_job_store_session_factory)
    retried, disposition = retry_store.claim("failed-no-result-key")
    assert disposition == "claimed"
    assert retried["claim_generation"] == claimed["claim_generation"] + 1


@pytest.mark.parametrize("terminal_method", ["complete", "fail"])
def test_stale_generation_cannot_persist_terminal_writes(
    database_job_store_session_factory, terminal_method
):
    old_store = DatabaseJobStore(database_job_store_session_factory)
    claimed, _ = old_store.claim(
        f"stale-terminal-{terminal_method}",
        report_values=_report_values(f"stale-terminal-{terminal_method}"),
    )
    old_store.mark_running(claimed["job_id"])
    job_id = UUID(claimed["job_id"])
    now = datetime.now(timezone.utc) + timedelta(hours=2)
    with database_job_store_session_factory() as recovery_session:
        recovered = JobRepository(recovery_session).recover_stale_running(
            timedelta(hours=1), now=now
        )
        assert recovered == 1
        recovery_session.commit()

    new_store = DatabaseJobStore(database_job_store_session_factory)
    replacement, disposition = new_store.claim(f"stale-terminal-{terminal_method}")
    assert disposition == "claimed"
    assert replacement["claim_generation"] > claimed["claim_generation"]

    with pytest.raises(RuntimeError, match="claim|generation|owned"):
        if terminal_method == "complete":
            old_store.complete(
                claimed["job_id"], _processing_result(), _processing_counts(), 0.1
            )
        else:
            old_store.fail(
                claimed["job_id"], _processing_counts(), 0.1,
                result=_processing_result(valid=False),
            )

    with database_job_store_session_factory() as verify_session:
        job = verify_session.get(Job, job_id)
        assert job.status == "RUNNING"
        assert job.claim_generation == replacement["claim_generation"]
        assert job.result is None
        assert verify_session.scalar(select(func.count(Holding.id))) == 0
        assert verify_session.scalar(select(func.count(Transaction.id))) == 0


def test_completion_rolls_back_holdings_when_later_mapping_fails(
    database_job_store_session_factory,
):
    store = DatabaseJobStore(database_job_store_session_factory)
    claimed, _ = store.claim(
        "completion-rollback-key", report_values=_report_values("completion-rollback")
    )
    store.mark_running(claimed["job_id"])
    invalid = _processing_result()
    invalid["cas_data"]["schemes"].append({"scheme_name": "Missing AMC"})

    with pytest.raises(ValueError, match="requires scheme_name and amc"):
        store.complete(claimed["job_id"], invalid, _processing_counts(), 0.2)

    with database_job_store_session_factory() as verify_session:
        job = verify_session.get(Job, UUID(claimed["job_id"]))
        assert job.status == "FAILED"
        assert job.error_code == "PERSISTENCE_FAILED"
        assert job.result is None
        assert verify_session.scalar(select(func.count(Holding.id))) == 0
        assert verify_session.scalar(select(func.count(Transaction.id))) == 0
        assert verify_session.scalar(select(func.count(Result.id))) == 0


def test_completion_rolls_back_flushed_records_when_result_insert_fails(
    database_job_store_session_factory, monkeypatch
):
    store = DatabaseJobStore(database_job_store_session_factory)
    claimed, _ = store.claim(
        "completion-result-insert-failure",
        report_values=_report_values("completion-result-insert-failure"),
    )
    store.mark_running(claimed["job_id"])

    def fail_result_insert(*args, **kwargs):
        raise RuntimeError("controlled result insert failure")

    monkeypatch.setattr(ResultRepository, "create", fail_result_insert)
    with pytest.raises(RuntimeError, match="controlled result insert failure"):
        store.complete(
            claimed["job_id"], _processing_result(), _processing_counts(), 0.2
        )

    with database_job_store_session_factory() as verify_session:
        job = verify_session.get(Job, UUID(claimed["job_id"]))
        assert job.status == "FAILED"
        assert job.error_code == "PERSISTENCE_FAILED"
        assert job.result is None
        assert job.report_id == job.report.id
        assert verify_session.scalar(select(func.count(Holding.id))) == 0
        assert verify_session.scalar(select(func.count(Transaction.id))) == 0
        assert verify_session.scalar(select(func.count(Result.id))) == 0


def test_repeated_completion_attempt_cannot_duplicate_persisted_records(
    database_job_store_session_factory,
):
    store = DatabaseJobStore(database_job_store_session_factory)
    claimed, _ = store.claim(
        "repeated-completion-attempt",
        report_values=_report_values("repeated-completion-attempt"),
    )
    store.mark_running(claimed["job_id"])
    first = store.complete(
        claimed["job_id"], _processing_result(), _processing_counts(), 0.2
    )

    with pytest.raises(ValueError, match="No active database claim"):
        store.complete(
            claimed["job_id"], _processing_result(), _processing_counts(), 0.2
        )

    assert first["status"] == "COMPLETED"
    with database_job_store_session_factory() as verify_session:
        job = verify_session.get(Job, UUID(claimed["job_id"]))
        assert job.status == "COMPLETED"
        assert verify_session.scalar(select(func.count(Holding.id))) == 1
        assert verify_session.scalar(select(func.count(Transaction.id))) == 1
        assert verify_session.scalar(select(func.count(Result.id))) == 1


def test_failure_rolls_back_result_when_terminal_generation_check_fails(
    database_job_store_session_factory, monkeypatch
):
    store = DatabaseJobStore(database_job_store_session_factory)
    claimed, _ = store.claim(
        "failure-rollback-key", report_values=_report_values("failure-rollback")
    )
    store.mark_running(claimed["job_id"])

    def reject_finish(repository, job_id, claim_generation, **kwargs):
        return JobFinishResult(
            repository.get_by_id(job_id), False, "ownership_lost"
        )

    monkeypatch.setattr(JobRepository, "finish", reject_finish)
    with pytest.raises(RuntimeError, match="ownership was lost"):
        store.fail(
            claimed["job_id"], _processing_counts(), 0.2,
            result=_processing_result(valid=False),
        )

    with database_job_store_session_factory() as verify_session:
        job = verify_session.get(Job, UUID(claimed["job_id"]))
        assert job.status == "RUNNING"
        assert job.result is None
        assert verify_session.scalar(select(func.count(Result.id))) == 0

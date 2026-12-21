"""Isolated repository and adapter tests using an in-memory SQLite database."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import ArbitrageFund, Holding, Job, Report, Transaction
from app.db.persistence import PersistenceAdapter
from app.db.repositories import (
    ArbitrageFundRepository,
    HoldingRepository,
    JobRepository,
    ReportRepository,
    ResultRepository,
    TransactionRepository,
)
from app.db.session import Base


@pytest.fixture
def db_session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


def _report_values(file_hash="a" * 64):
    return {
        "file_hash": file_hash,
        "filename": "statement.pdf",
        "investor_ref": "INV-TEST",
    }


def _valid_cas_data():
    return {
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
    }


def test_report_repository_preserves_repeated_snapshots(db_session):
    repository = ReportRepository(db_session)
    first = repository.create_snapshot(**_report_values())
    second = repository.create_snapshot(**_report_values())
    db_session.flush()

    assert first.id != second.id
    assert len(repository.find_by_file_hash("a" * 64)) == 2
    assert repository.get_by_id(first.id) is first
    assert len(repository.find_by_investor_ref("INV-TEST")) == 2


def test_job_repository_updates_status_and_exposes_result(db_session):
    report = ReportRepository(db_session).create_snapshot(**_report_values())
    repository = JobRepository(db_session)
    job = repository.create(report.id)
    claim = repository.claim(job.id)
    assert claim.claimed
    finished = repository.finish(
        job.id,
        claim.job.claim_generation,
        status="FAILED",
        error_code="TEST_ERROR",
        error_message="Expected test failure",
    )
    assert finished.finished
    db_session.flush()

    assert repository.get_by_id(job.id).status == "FAILED"
    assert repository.get_by_id(job.id).error_code == "TEST_ERROR"


def test_holding_repository_preserves_opening_and_closing_values(db_session):
    report = ReportRepository(db_session).create_snapshot(**_report_values())
    repository = HoldingRepository(db_session)
    holding = repository.create(
        report.id,
        amc="Example AMC",
        scheme_name="Example Fund",
        opening_units=Decimal("10.500000"),
        closing_units=Decimal("12.500000"),
        closing_nav=Decimal("20.000000"),
        valuation=Decimal("250.00"),
        as_of_date=date(2026, 6, 30),
    )

    assert repository.get_by_report(report.id) == [holding]
    assert repository.get_by_investor_ref("INV-TEST") == [holding]
    assert holding.opening_units == Decimal("10.500000")
    assert holding.closing_units == Decimal("12.500000")


def test_transaction_dedupe_is_scoped_to_snapshot_holding(db_session):
    adapter = PersistenceAdapter(db_session)
    first = adapter.persist_processing(
        report_values=_report_values(),
        cas_data=_valid_cas_data(),
        processing_result={"score": Decimal("1.25")},
    )
    second = adapter.persist_processing(
        report_values=_report_values(),
        cas_data=_valid_cas_data(),
        processing_result={"score": 1.25},
    )

    assert first.holdings[0].id != second.holdings[0].id
    assert first.transactions[0].dedupe_key == second.transactions[0].dedupe_key
    assert db_session.scalar(select(func.count(Transaction.id))) == 2
    assert first.result.result_json == {"score": 1.25}
    assert first.job.status == "COMPLETED"
    assert second.job.status == "COMPLETED"
    assert first.job.result is first.result
    assert second.job.result is second.result


def test_transaction_repository_rejects_duplicate_within_same_holding(db_session):
    report = ReportRepository(db_session).create_snapshot(**_report_values())
    holding = HoldingRepository(db_session).create(
        report.id, amc="Example AMC", scheme_name="Example Fund"
    )
    repository = TransactionRepository(db_session)
    values = {
        "txn_date": date(2026, 2, 15),
        "txn_type": "Purchase",
        "dedupe_key": "b" * 64,
    }
    repository.create(holding.id, **values)
    with pytest.raises(IntegrityError):
        repository.create(holding.id, **values)
    db_session.rollback()


def test_result_repository_round_trip(db_session):
    report = ReportRepository(db_session).create_snapshot(**_report_values())
    job = JobRepository(db_session).create(report.id)
    repository = ResultRepository(db_session)
    result = repository.create(job.id, result_json={"ok": True, "count": 2})

    assert repository.get_by_job(job.id) is result
    assert result.result_json == {"ok": True, "count": 2}


def test_adapter_rolls_back_everything_on_mapping_failure(db_session):
    invalid_data = _valid_cas_data()
    invalid_data["schemes"][0]["amc"] = None

    with pytest.raises(ValueError, match="requires scheme_name and amc"):
        PersistenceAdapter(db_session).persist_processing(
            report_values=_report_values(),
            cas_data=invalid_data,
            processing_result={"should": "roll back"},
        )

    assert db_session.scalar(select(func.count(Report.id))) == 0
    assert db_session.scalar(select(func.count(Job.id))) == 0
    assert db_session.scalar(select(func.count(Holding.id))) == 0


def test_arbitrage_repository_preserves_history_and_returns_latest(db_session):
    repository = ArbitrageFundRepository(db_session)
    repository.create(
        amc="Example AMC", scheme_name="Fund", isin=" inf000000001 ",
        nav=Decimal("10.00"), nav_date=date(2026, 1, 1), source="test",
    )
    repository.create(
        amc="Example AMC", scheme_name="Fund", isin="INF000000001",
        nav=Decimal("11.00"), nav_date=date(2026, 2, 1), source="test",
    )

    history = repository.get_nav_history("INF000000001")
    reference = repository.get_latest_reference_data()

    assert len(history) == 2
    assert reference[0]["isin"] == "INF000000001"
    assert reference[0]["nav"] == 11.0

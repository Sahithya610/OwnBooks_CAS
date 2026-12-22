"""Database snapshot loading tests for historical comparison."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.changes import HistoricalComparisonService
from app.db.models import Holding, Job, Report, Result
from app.db.session import Base


@pytest.fixture
def history_session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


def _snapshot_row(
    session,
    *,
    report_id,
    investor_ref="INV-A",
    received_at,
    job_status="COMPLETED",
    result_json=None,
    with_result=True,
    holdings=(),
):
    report = Report(
        id=UUID(int=report_id),
        file_hash=f"{report_id:064x}"[-64:],
        filename=f"report-{report_id}.pdf",
        investor_ref=investor_ref,
        received_at=received_at,
    )
    session.add(report)
    session.flush()
    job = Job(
        report_id=report.id,
        status=job_status,
        finished_at=received_at if job_status == "COMPLETED" else None,
    )
    session.add(job)
    session.flush()
    if with_result:
        persisted_result = result_json
        if persisted_result is None:
            persisted_result = {
                "is_complete": True,
                "cas_data": {
                    "statement_period": {"end": "2026-06-30"},
                },
            }
        session.add(Result(
            job_id=job.id,
            result_json=persisted_result,
        ))
    for values in holdings:
        session.add(Holding(report_id=report.id, **values))
    session.flush()
    return report


def _holding(
    *,
    folio_hash="folio-a",
    isin="INF000000001",
    closing_units=Decimal("10.000000"),
    closing_nav=Decimal("20.000000"),
    valuation=Decimal("200.00"),
    scheme_name="Example Fund",
):
    return {
        "amc": "Example AMC",
        "scheme_name": scheme_name,
        "folio_hash": folio_hash,
        "isin": isin,
        "closing_units": closing_units,
        "closing_nav": closing_nav,
        "valuation": valuation,
        "as_of_date": date(2026, 6, 30),
    }


def _received(days_ago):
    return datetime(2026, 12, 1, tzinfo=timezone.utc) - timedelta(days=days_ago)


def test_service_selects_latest_completed_snapshot_for_exact_investor_and_report(
    history_session,
):
    earlier = _snapshot_row(
        history_session,
        report_id=1,
        received_at=_received(3),
        holdings=[_holding(folio_hash="not-selected")],
    )
    latest = _snapshot_row(
        history_session,
        report_id=2,
        received_at=_received(2),
        holdings=[_holding(closing_units=Decimal("11.000000"))],
    )
    current = _snapshot_row(
        history_session,
        report_id=3,
        received_at=_received(1),
        holdings=[_holding(closing_units=Decimal("12.000000"))],
    )
    _snapshot_row(
        history_session,
        report_id=4,
        investor_ref="INV-B",
        received_at=_received(0),
        holdings=[_holding(folio_hash="other-investor")],
    )

    result = HistoricalComparisonService(history_session).compare_report(
        current.id, "INV-A"
    )

    assert result.previous_report_id == latest.id
    assert result.previous_report_id != earlier.id
    assert result.current_report_id == current.id
    unit_change = next(change for change in result.changes if change.change_type == "UNITS_INCREASED")
    assert unit_change.prior_units == Decimal("11.000000")
    assert unit_change.current_units == Decimal("12.000000")
    assert all(change.change_type != "REMOVED_HOLDING" for change in result.changes)
    assert earlier.id != result.previous_report_id


def test_only_completed_jobs_with_results_are_eligible(history_session):
    eligible = _snapshot_row(
        history_session,
        report_id=10,
        received_at=_received(3),
        holdings=[_holding()],
    )
    _snapshot_row(
        history_session,
        report_id=11,
        received_at=_received(2),
        job_status="FAILED",
        holdings=[_holding(closing_units=Decimal("99"))],
    )
    _snapshot_row(
        history_session,
        report_id=12,
        received_at=_received(1),
        with_result=False,
        holdings=[_holding(closing_units=Decimal("88"))],
    )
    current = _snapshot_row(
        history_session,
        report_id=13,
        received_at=_received(0),
        holdings=[_holding(closing_units=Decimal("11"))],
    )

    result = HistoricalComparisonService(history_session).compare_report(
        current.id, "INV-A"
    )

    assert result.previous_report_id == eligible.id
    assert all(change.prior_units != Decimal("99") for change in result.changes)
    assert all(change.prior_units != Decimal("88") for change in result.changes)


def test_report_id_tie_break_is_deterministic_and_self_is_never_previous(
    history_session,
):
    timestamp = _received(1)
    low_id = _snapshot_row(
        history_session,
        report_id=20,
        received_at=timestamp,
        holdings=[_holding(closing_units=Decimal("20"))],
    )
    high_id = _snapshot_row(
        history_session,
        report_id=21,
        received_at=timestamp,
        holdings=[_holding(closing_units=Decimal("21"))],
    )
    current = _snapshot_row(
        history_session,
        report_id=22,
        received_at=timestamp,
        holdings=[_holding(closing_units=Decimal("22"))],
    )

    compared = HistoricalComparisonService(history_session).compare_report(
        current.id, "INV-A"
    )

    assert compared.previous_report_id == high_id.id
    assert compared.previous_report_id != current.id
    assert compared.previous_report_id != low_id.id

    first_only = _snapshot_row(
        history_session,
        report_id=23,
        investor_ref="INV-C",
        received_at=timestamp,
        holdings=[_holding()],
    )
    first_result = HistoricalComparisonService(history_session).compare_report(
        first_only.id, "INV-C"
    )
    assert first_result.previous_report_id is None
    assert first_result.status == "FIRST_REPORT"


def test_decimal_and_null_values_are_preserved_from_persisted_holdings(history_session):
    previous = _snapshot_row(
        history_session,
        report_id=30,
        received_at=_received(1),
        holdings=[_holding(
            closing_units=None,
            closing_nav=Decimal("12.340000"),
            valuation=None,
        )],
    )
    current = _snapshot_row(
        history_session,
        report_id=31,
        received_at=_received(0),
        holdings=[_holding(
            closing_units=Decimal("0.000000"),
            closing_nav=Decimal("12.340000"),
            valuation=Decimal("0.00"),
        )],
    )

    result = HistoricalComparisonService(history_session).compare_report(
        current.id, "INV-A"
    )

    units = next(change for change in result.changes if change.change_type == "UNITS_UNAVAILABLE")
    nav = next(change for change in result.changes if change.change_type == "NAV_UNCHANGED")
    valuation = next(
        change for change in result.changes
        if change.change_type == "VALUATION_UNAVAILABLE"
    )
    assert units.prior_units is None and units.current_units == Decimal("0.000000")
    assert nav.prior_nav == Decimal("12.340000")
    assert nav.current_nav == Decimal("12.340000")
    assert valuation.prior_valuation is None
    assert valuation.current_valuation == Decimal("0.00")
    assert previous.id == result.previous_report_id


def test_missing_explicit_completeness_is_not_inferred_from_completed_job_or_is_valid(
    history_session,
):
    previous = _snapshot_row(
        history_session,
        report_id=40,
        received_at=_received(1),
        result_json={"is_valid": True},
        holdings=[_holding()],
    )
    current = _snapshot_row(
        history_session,
        report_id=41,
        received_at=_received(0),
        holdings=[_holding(closing_units=Decimal("11"))],
    )

    result = HistoricalComparisonService(history_session).compare_report(
        current.id, "INV-A"
    )

    assert result.status == "INCOMPLETE"
    assert result.previous_report_id == previous.id
    assert result.changes == ()
    assert result.warnings == (
        "PREVIOUS_SNAPSHOT_INCOMPLETE; comparisons were not performed",
    )


def test_missing_current_completeness_marks_current_snapshot_incomplete(history_session):
    _snapshot_row(
        history_session,
        report_id=42,
        received_at=_received(1),
        holdings=[_holding()],
    )
    current = _snapshot_row(
        history_session,
        report_id=43,
        received_at=_received(0),
        result_json={"is_valid": True},
        holdings=[_holding(folio_hash="current-only", closing_units=Decimal("11"))],
    )

    result = HistoricalComparisonService(history_session).compare_report(
        current.id, "INV-A"
    )

    assert result.status == "INCOMPLETE"
    assert result.changes == ()
    assert any("CURRENT_SNAPSHOT_INCOMPLETE" in warning for warning in result.warnings)


def test_ambiguous_persisted_identities_are_delegated_to_detector(history_session):
    duplicate = _holding()
    previous = _snapshot_row(
        history_session,
        report_id=50,
        received_at=_received(1),
        holdings=[duplicate, _holding(scheme_name="Duplicate Fund")],
    )
    current = _snapshot_row(
        history_session,
        report_id=51,
        received_at=_received(0),
        holdings=[duplicate, _holding(scheme_name="Duplicate Fund")],
    )

    result = HistoricalComparisonService(history_session).compare_report(
        current.id, "INV-A"
    )

    ambiguous = [change for change in result.changes if change.change_type == "AMBIGUOUS_MATCH"]
    assert result.previous_report_id == previous.id
    assert len(ambiguous) == 1
    assert len(ambiguous[0].prior_holding_ids) == 2
    assert len(ambiguous[0].current_holding_ids) == 2


def test_current_report_must_be_completed_for_the_exact_investor(history_session):
    current = _snapshot_row(
        history_session,
        report_id=60,
        investor_ref="INV-A",
        received_at=_received(0),
    )

    with pytest.raises(LookupError, match="completed report"):
        HistoricalComparisonService(history_session).compare_report(current.id, "INV-B")

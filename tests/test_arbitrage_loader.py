"""Reference NAV CSV ingestion and database retrieval tests."""

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.arbitrage.loader import (
    ArbitrageDataError,
    ArbitrageReferenceUnavailableError,
    get_database_reference_data,
    load_arbitrage_funds,
)
from app.db.models import ArbitrageFund
from app.db.repositories.arbitrage_fund import (
    ArbitrageFundRepository,
    ArbitrageReferenceConflictError,
)
from app.db.session import Base
from app.services.fund_matcher import match_funds


@pytest.fixture
def db_session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


def _write_csv(tmp_path, rows, *, header="amc,scheme_name,isin,scheme_code,nav,nav_date"):
    path = tmp_path / "nav.csv"
    path.write_text(header + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return path


def test_load_valid_nav_csv_normalizes_isin_and_keeps_history(db_session, tmp_path):
    first_csv = _write_csv(
        tmp_path,
        ["Example AMC,Example Fund, inf000123456 ,1001,10.25,2026-01-31"],
    )
    first = load_arbitrage_funds(db_session, first_csv, source="provider-a")
    second_csv = _write_csv(
        tmp_path,
        ["Example AMC,Example Fund,INF000123456,1001,10.75,2026-02-28"],
    )
    second = load_arbitrage_funds(db_session, second_csv, source="provider-a")

    history = ArbitrageFundRepository(db_session).get_nav_history("inf000123456")
    assert first.inserted_count == second.inserted_count == 1
    assert first.source == "provider-a"
    assert first.isins == ("INF000123456",)
    assert [fund.nav_date for fund in history] == [date(2026, 1, 31), date(2026, 2, 28)]
    assert db_session.scalar(select(func.count(ArbitrageFund.id))) == 2


@pytest.mark.parametrize(
    "header,row,message",
    [
        (
            "amc,isin,nav,nav_date",
            "Example AMC,INF000123456,10,2026-01-31",
            "missing required column.*scheme_name",
        ),
        (
            "amc,scheme_name,isin,nav,nav_date",
            "Example AMC,,INF000123456,10,2026-01-31",
            "scheme_name is required",
        ),
        (
            "amc,scheme_name,isin,nav,nav_date",
            "Example AMC,Example Fund,INF000123456,not-a-nav,2026-01-31",
            "NAV must be a finite positive number",
        ),
        (
            "amc,scheme_name,isin,nav,nav_date",
            "Example AMC,Example Fund,INF000123456,10,31-01-2026",
            "nav_date must use YYYY-MM-DD",
        ),
    ],
)
def test_invalid_or_missing_reference_fields_reject_the_load(
    db_session, tmp_path, header, row, message
):
    csv_path = _write_csv(tmp_path, [row], header=header)

    with pytest.raises(ArbitrageDataError, match=message):
        load_arbitrage_funds(db_session, csv_path, source="provider-a")

    assert db_session.scalar(select(func.count(ArbitrageFund.id))) == 0


def test_duplicate_normalized_isin_and_date_is_rejected(db_session, tmp_path):
    csv_path = _write_csv(tmp_path, [
        "Example AMC,Example Fund,INF000123456,1001,10,2026-01-31",
        "Example AMC,Example Fund, inf000123456 ,1001,11,2026-01-31",
    ])

    with pytest.raises(ArbitrageDataError, match="duplicate observation"):
        load_arbitrage_funds(db_session, csv_path, source="provider-a")
    assert db_session.scalar(select(func.count(ArbitrageFund.id))) == 0


def test_latest_nav_selection_and_deterministic_same_date_tie(db_session):
    repository = ArbitrageFundRepository(db_session)
    repository.create(
        amc="Example AMC", scheme_name="Example Fund", isin=" inf000123456 ",
        nav=Decimal("10.00"), nav_date=date(2026, 2, 28), source="provider-a",
        loaded_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
    )
    repository.create(
        amc="Example AMC", scheme_name="Example Fund", isin="INF000123456",
        nav=Decimal("11.00"), nav_date=date(2026, 2, 28), source="provider-a",
        loaded_at=datetime(2026, 3, 2, tzinfo=timezone.utc),
    )
    repository.create(
        amc="Example AMC", scheme_name="Example Fund", isin="INF000123456",
        nav=Decimal("12.00"), nav_date=date(2026, 1, 31), source="provider-a",
        loaded_at=datetime(2026, 3, 3, tzinfo=timezone.utc),
    )

    latest = get_database_reference_data(db_session, source="provider-a")

    assert len(latest) == 1
    assert latest[0]["nav"] == Decimal("11.00")
    assert latest[0]["nav_date"] == "2026-02-28"
    assert latest[0]["source"] == "provider-a"


def test_as_of_lookup_selects_exact_or_previous_date_and_preserves_decimal(db_session):
    repository = ArbitrageFundRepository(db_session)
    repository.create(
        amc="Example AMC", scheme_name="Example Fund", isin="INF000123456",
        nav=Decimal("10.125001"), nav_date=date(2026, 1, 31), source="provider-a",
    )
    repository.create(
        amc="Example AMC", scheme_name="Example Fund", isin="INF000123456",
        nav=Decimal("10.250001"), nav_date=date(2026, 2, 28), source="provider-a",
    )

    exact = repository.get_latest_nav_on_or_before(
        " inf000123456 ", date(2026, 2, 28), source="provider-a"
    )
    previous = repository.get_latest_nav_on_or_before(
        "INF000123456", date(2026, 2, 15), source="provider-a"
    )

    assert exact.nav_date == date(2026, 2, 28)
    assert exact.nav == Decimal("10.250001")
    assert previous.nav_date == date(2026, 1, 31)
    assert previous.nav == Decimal("10.125001")


def test_as_of_lookup_rejects_future_only_and_reports_missing_isin(db_session):
    repository = ArbitrageFundRepository(db_session)
    repository.create(
        amc="Example AMC", scheme_name="Example Fund", isin="INF000123456",
        nav=Decimal("10.25"), nav_date=date(2026, 3, 1), source="provider-a",
    )

    assert repository.get_latest_nav_on_or_before(
        "INF000123456", date(2026, 2, 28), source="provider-a"
    ) is None
    assert repository.get_latest_nav_on_or_before(
        "", date(2026, 3, 2), source="provider-a"
    ) is None
    assert repository.get_latest_nav_on_or_before(
        "INF000999999", date(2026, 3, 2), source="provider-a"
    ) is None


def test_as_of_lookup_requires_explicit_source_for_multiple_sources(db_session):
    repository = ArbitrageFundRepository(db_session)
    for source, nav in (("provider-a", "10.25"), ("provider-b", "10.30")):
        repository.create(
            amc="Example AMC", scheme_name="Example Fund", isin="INF000123456",
            nav=Decimal(nav), nav_date=date(2026, 2, 28), source=source,
        )

    with pytest.raises(ArbitrageReferenceConflictError) as exc_info:
        repository.get_latest_nav_on_or_before("INF000123456", date(2026, 2, 28))

    assert {record.source for record in exc_info.value.records} == {
        "provider-a", "provider-b"
    }
    selected = repository.get_latest_nav_on_or_before(
        "INF000123456", date(2026, 2, 28), source="provider-b"
    )
    assert selected.source == "provider-b"
    assert selected.nav == Decimal("10.30")


def test_repeated_identical_csv_import_is_idempotent(db_session, tmp_path):
    csv_path = _write_csv(
        tmp_path,
        ["Example AMC,Example Fund,INF000123456,1001,10.250001,2026-02-28"],
    )

    first = load_arbitrage_funds(db_session, csv_path, source="provider-a")
    second = load_arbitrage_funds(db_session, csv_path, source="provider-a")

    assert first.inserted_count == 1
    assert second.inserted_count == 0
    assert db_session.scalar(select(func.count(ArbitrageFund.id))) == 1
    assert ArbitrageFundRepository(db_session).get_nav_history("INF000123456")[0].nav == Decimal("10.250001")


def test_repeated_csv_import_with_changed_observation_is_rejected(db_session, tmp_path):
    first_csv = _write_csv(
        tmp_path,
        ["Example AMC,Example Fund,INF000123456,1001,10.25,2026-02-28"],
    )
    changed_csv = tmp_path / "changed.csv"
    changed_csv.write_text(
        "amc,scheme_name,isin,scheme_code,nav,nav_date\n"
        "Example AMC,Example Fund,INF000123456,1001,10.30,2026-02-28\n",
        encoding="utf-8",
    )
    load_arbitrage_funds(db_session, first_csv, source="provider-a")

    with pytest.raises(ArbitrageDataError, match="Conflicting repeated reference"):
        load_arbitrage_funds(db_session, changed_csv, source="provider-a")

    assert db_session.scalar(select(func.count(ArbitrageFund.id))) == 1


def test_reference_retrieval_reports_empty_source(db_session):
    with pytest.raises(ArbitrageReferenceUnavailableError, match="provider-a"):
        get_database_reference_data(db_session, source="provider-a")


def test_database_reference_rows_are_compatible_with_fund_matcher(db_session, tmp_path):
    csv_path = _write_csv(
        tmp_path,
        ["Example AMC,Example Fund,INF000123456,1001,10.25,2026-02-28"],
    )
    load_arbitrage_funds(db_session, csv_path, source="provider-a")
    reference_data = get_database_reference_data(db_session, source="provider-a")
    cas_data = {"schemes": [{
        "amc": "Example AMC",
        "scheme_name": "CAS Example Fund",
        "scheme_code": None,
        "isin": "inf000123456",
        "folio": "FOL-1",
        "opening_units": 1,
        "closing_units": 1,
        "nav": 10.5,
        "valuation": 10.5,
        "transactions": [],
    }]}

    result = match_funds(cas_data, reference_data=reference_data)

    assert result["matched_count"] == 1
    assert result["matched"][0]["reference_fund"]["source"] == "provider-a"
    assert result["matched"][0]["reference_fund"]["isin"] == "INF000123456"

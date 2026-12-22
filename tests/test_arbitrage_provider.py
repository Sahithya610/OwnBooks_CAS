"""Tests for the short-lived-session database reference provider."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.arbitrage.loader import ArbitrageReferenceUnavailableError
from app.arbitrage.provider import DatabaseArbitrageReferenceProvider
from app.db.models import ArbitrageFund
from app.db.repositories.arbitrage_fund import (
    ArbitrageFundRepository,
    ArbitrageReferenceConflictError,
)
from app.db.session import Base
from app.services.fund_matcher import load_default_reference_data, match_funds


@pytest.fixture
def reference_session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'reference-provider.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _insert_observation(
    session_factory,
    *,
    nav,
    nav_date,
    source="provider-a",
    isin="INF000123456",
):
    with session_factory() as session:
        ArbitrageFundRepository(session).create(
            amc="Example AMC",
            scheme_name="Example Fund",
            isin=isin,
            scheme_code="1001",
            nav=Decimal(str(nav)) if nav is not None else None,
            nav_date=nav_date,
            source=source,
        )
        session.commit()


def _valid_cas_data():
    return {"schemes": [{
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


def test_provider_returns_latest_rows_compatible_with_fund_matcher(
    reference_session_factory,
):
    _insert_observation(
        reference_session_factory, nav="10.25", nav_date=date(2026, 1, 31)
    )
    _insert_observation(
        reference_session_factory, nav="10.75", nav_date=date(2026, 2, 28)
    )
    provider = DatabaseArbitrageReferenceProvider(
        reference_session_factory, source="provider-a"
    )

    reference_data = provider()
    result = match_funds(_valid_cas_data(), reference_data=reference_data)

    assert len(reference_data) == 1
    assert reference_data[0] == {
        "amc": "Example AMC",
        "scheme_name": "Example Fund",
        "isin": "INF000123456",
        "scheme_code": "1001",
        "nav": Decimal("10.75"),
        "nav_date": "2026-02-28",
        "source": "provider-a",
    }
    assert result["matched_count"] == 1
    assert result["matched"][0]["reference_fund"]["source"] == "provider-a"


def test_provider_excludes_invalid_and_nonpositive_nav_observations(
    reference_session_factory,
):
    _insert_observation(
        reference_session_factory, nav="10.25", nav_date=date(2026, 1, 31)
    )
    _insert_observation(
        reference_session_factory, nav="0", nav_date=date(2026, 2, 28)
    )
    _insert_observation(
        reference_session_factory, nav=None, nav_date=date(2026, 3, 31)
    )
    provider = DatabaseArbitrageReferenceProvider(
        reference_session_factory, source="provider-a"
    )

    reference_data = provider.get_reference_data()

    assert len(reference_data) == 1
    assert reference_data[0]["nav"] == Decimal("10.25")
    assert reference_data[0]["nav_date"] == "2026-01-31"


def test_provider_as_of_lookup_selects_latest_eligible_and_excludes_future(
    reference_session_factory,
):
    _insert_observation(
        reference_session_factory, nav="10.00", nav_date=date(2026, 1, 31)
    )
    _insert_observation(
        reference_session_factory, nav="10.25", nav_date=date(2026, 2, 28)
    )
    _insert_observation(
        reference_session_factory, nav="11.00", nav_date=date(2026, 3, 31)
    )
    provider = DatabaseArbitrageReferenceProvider(
        reference_session_factory, source="provider-a"
    )

    observation = provider.get_nav_on_or_before(
        "inf000123456", date(2026, 3, 1)
    )
    future_only = provider.get_nav_on_or_before(
        "INF000123456", date(2026, 1, 30)
    )

    assert observation == {
        "amc": "Example AMC",
        "scheme_name": "Example Fund",
        "isin": "INF000123456",
        "scheme_code": "1001",
        "nav": Decimal("10.25"),
        "nav_date": "2026-02-28",
        "source": "provider-a",
    }
    assert future_only is None


def test_provider_uses_its_explicit_source_for_both_lookup_methods(
    reference_session_factory,
):
    _insert_observation(
        reference_session_factory,
        nav="10.25",
        nav_date=date(2026, 2, 28),
        source="provider-a",
    )
    _insert_observation(
        reference_session_factory,
        nav="10.50",
        nav_date=date(2026, 2, 28),
        source="provider-b",
    )
    provider = DatabaseArbitrageReferenceProvider(
        reference_session_factory, source="provider-b"
    )

    assert provider()[0]["nav"] == Decimal("10.50")
    assert provider.get_nav_on_or_before(
        "INF000123456", date(2026, 2, 28), source="provider-b"
    )["nav"] == Decimal("10.50")
    with pytest.raises(ValueError, match="must match the provider"):
        provider.get_nav_on_or_before(
            "INF000123456", date(2026, 2, 28), source="provider-a"
        )


def test_provider_propagates_repository_source_conflicts(
    reference_session_factory, monkeypatch
):
    conflict = ArbitrageReferenceConflictError(
        "INF000123456",
        date(2026, 2, 28),
        [SimpleNamespace(source="provider-a"), SimpleNamespace(source="provider-b")],
    )

    def raise_conflict(*args, **kwargs):
        raise conflict

    monkeypatch.setattr(
        ArbitrageFundRepository,
        "get_latest_nav_on_or_before",
        raise_conflict,
    )
    provider = DatabaseArbitrageReferenceProvider(
        reference_session_factory, source="provider-a"
    )

    with pytest.raises(ArbitrageReferenceConflictError) as exc_info:
        provider.get_nav_on_or_before("INF000123456", date(2026, 3, 1))

    assert exc_info.value is conflict


def test_provider_reports_missing_current_data_and_returns_none_for_missing_as_of(
    reference_session_factory,
):
    provider = DatabaseArbitrageReferenceProvider(
        reference_session_factory, source="provider-a"
    )

    with pytest.raises(ArbitrageReferenceUnavailableError, match="provider-a"):
        provider.get_reference_data()
    assert provider.get_nav_on_or_before(
        "INF000123456", date(2026, 3, 1)
    ) is None


def test_provider_closes_each_session_before_returning_values(reference_session_factory):
    sessions = []

    class SessionTracker:
        def __init__(self, session):
            self.session = session
            self.closed = False

        def __enter__(self):
            self.session.__enter__()
            return self.session

        def __exit__(self, exc_type, exc_value, traceback):
            try:
                return self.session.__exit__(exc_type, exc_value, traceback)
            finally:
                self.closed = True

    def tracked_factory():
        tracked = SessionTracker(reference_session_factory())
        sessions.append(tracked)
        return tracked

    _insert_observation(
        reference_session_factory, nav="10.25", nav_date=date(2026, 2, 28)
    )
    provider = DatabaseArbitrageReferenceProvider(
        tracked_factory, source="provider-a"
    )

    rows = provider.get_reference_data()
    observation = provider.get_nav_on_or_before(
        "INF000123456", date(2026, 3, 1)
    )

    assert len(rows) == 1
    assert observation["nav"] == Decimal("10.25")
    assert len(sessions) == 2
    assert all(session.closed for session in sessions)
    assert not isinstance(observation, ArbitrageFund)


def test_csv_reference_matching_remains_available_without_database_provider():
    reference_data = load_default_reference_data()
    scheme = reference_data[0]
    cas_data = {"schemes": [{
        **_valid_cas_data()["schemes"][0],
        "isin": scheme["isin"],
    }]}

    result = match_funds(cas_data, reference_data=reference_data)

    assert result["matched_count"] == 1

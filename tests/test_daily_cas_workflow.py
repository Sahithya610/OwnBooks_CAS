"""Construction tests for the opt-in database daily workflow."""

import pytest

from app.arbitrage.provider import DatabaseArbitrageReferenceProvider
from app.config import settings
from app.db.session import SessionLocal
from app.scheduler import SchedulerConfig
from app.services.daily_cas_workflow import build_database_daily_scheduler


def test_database_daily_builder_uses_configured_source_and_injected_factory(
    monkeypatch,
):
    session_factory = lambda: pytest.fail("builder opened a database session")
    reports_provider = lambda: []
    monkeypatch.setattr(settings, "ARBITRAGE_REFERENCE_SOURCE", "provider-from-config")

    scheduler = build_database_daily_scheduler(
        session_factory=session_factory,
        reports_provider=reports_provider,
        config=SchedulerConfig(),
        fixtures=["cas_demo"],
    )

    provider = scheduler.database_reference_provider
    assert isinstance(provider, DatabaseArbitrageReferenceProvider)
    assert provider.source == "provider-from-config"
    assert provider._session_factory is session_factory
    assert scheduler.reports_provider is reports_provider
    assert scheduler.reference_data_provider is None


def test_database_daily_builder_accepts_explicit_source_and_defaults_to_session_local(
    monkeypatch,
):
    monkeypatch.setattr(settings, "ARBITRAGE_REFERENCE_SOURCE", None)

    scheduler = build_database_daily_scheduler(
        source="provider-explicit",
        config=SchedulerConfig(),
        fixtures=["cas_demo"],
    )

    assert scheduler.database_reference_provider.source == "provider-explicit"
    assert scheduler.database_reference_provider._session_factory is SessionLocal


@pytest.mark.parametrize("source", [None, "", "   "])
def test_database_daily_builder_requires_nonempty_source(monkeypatch, source):
    monkeypatch.setattr(settings, "ARBITRAGE_REFERENCE_SOURCE", None)

    with pytest.raises(ValueError, match="ARBITRAGE_REFERENCE_SOURCE"):
        build_database_daily_scheduler(
            source=source,
            session_factory=lambda: pytest.fail("source validation opened a session"),
            config=SchedulerConfig(),
            fixtures=["cas_demo"],
        )

"""Replaceable local data providers for the daily CAS batch workflow."""

from pathlib import Path
from typing import Protocol

from app.services.fund_matcher import load_reference_data


class CASReportsProvider(Protocol):
    def __call__(self) -> list[dict]: ...


class ArbitrageReferenceProvider(Protocol):
    def __call__(self) -> list[dict]: ...


class LocalSyntheticCASReportsProvider:
    """Return supported repository synthetic PDFs as batch report inputs."""

    FIXTURES = (
        "cas_demo", "cas_multi_page", "cas_multiple_folios",
        "cas_opening_balance", "cas_switch_transactions",
        "cas_password_protected",
    )

    def __init__(self, fixtures=None, *, repository_root=None):
        self.root = Path(repository_root or Path(__file__).resolve().parents[2])
        self.fixtures = tuple(fixtures or self.FIXTURES)

    def __call__(self) -> list[dict]:
        reports = []
        for fixture in self.fixtures:
            path = self.root / "data" / "synthetic_cas" / f"{fixture}.pdf"
            if not path.is_file():
                raise FileNotFoundError(f"Synthetic CAS fixture is missing: {path.name}")
            report = {"filename": path.name, "pdf_path": str(path)}
            if fixture == "cas_password_protected":
                from scripts.make_synthetic_cas import PASSWORD
                report["password"] = PASSWORD
            reports.append(report)
        return reports


class LocalArbitrageCSVProvider:
    """Load the bundled synthetic reference CSV once per provider call."""

    def __init__(self, csv_path=None, *, repository_root=None):
        root = Path(repository_root or Path(__file__).resolve().parents[2])
        self.csv_path = Path(csv_path) if csv_path else root / "data" / "sample" / "arbitrage.csv"

    def __call__(self) -> list[dict]:
        return load_reference_data(self.csv_path)


def build_local_daily_scheduler(*, config=None, fixtures=None):
    """Create the default replaceable local-provider daily workflow."""
    from app.scheduler import DailyCASScheduler, SchedulerConfig

    return DailyCASScheduler(
        reports_provider=LocalSyntheticCASReportsProvider(fixtures),
        reference_data_provider=LocalArbitrageCSVProvider(),
        config=config or SchedulerConfig.from_environment(),
    )


def _database_reference_provider(session_factory, source):
    """Construct the database NAV provider used by daily workflow builders."""
    from app.arbitrage.provider import DatabaseArbitrageReferenceProvider
    from app.config import settings

    selected_source = (
        settings.ARBITRAGE_REFERENCE_SOURCE if source is None else source
    )
    if not isinstance(selected_source, str) or not selected_source.strip():
        raise ValueError(
            "A nonempty ARBITRAGE_REFERENCE_SOURCE is required for the database workflow"
        )
    return DatabaseArbitrageReferenceProvider(session_factory, source=selected_source.strip())


def _database_session_factory(session_factory):
    from app.db.session import SessionLocal

    return session_factory if session_factory is not None else SessionLocal


def _persistent_job_store_factory(session_factory):
    """Build durable scheduled jobs lazily, never sharing one Session."""
    from app.services.database_job_store import DatabaseJobStore

    def factory():
        return DatabaseJobStore(session_factory)

    return factory


def build_database_daily_scheduler(
    *,
    config=None,
    fixtures=None,
    reports_provider=None,
    session_factory=None,
    source=None,
):
    """Create a daily workflow using the configured database NAV provider.

    ``source`` overrides ``ARBITRAGE_REFERENCE_SOURCE`` for explicit callers.
    A source must be configured; this builder never falls back to the sample
    CSV. Scheduled processing remains nonpersistent (process-local job
    tracking), preserving the Phase 4 behaviour for existing integrations.
    The database session factory is resolved lazily so constructing the
    existing local workflow remains independent of database configuration.
    """
    from app.scheduler import DailyCASScheduler, SchedulerConfig

    provider = _database_reference_provider(
        _database_session_factory(session_factory), source
    )
    return DailyCASScheduler(
        reports_provider=(
            reports_provider
            if reports_provider is not None
            else LocalSyntheticCASReportsProvider(fixtures)
        ),
        database_reference_provider=provider,
        config=config or SchedulerConfig.from_environment(),
    )


def build_persistent_daily_scheduler(
    *,
    config=None,
    fixtures=None,
    reports_provider=None,
    session_factory=None,
    source=None,
    scheduled_identity_resolver=None,
    job_store_factory=None,
    stale_recovery_after=None,
):
    """Create a daily workflow with durable jobs and trusted identity.

    Persistent scheduled processing requires a host-supplied
    ``scheduled_identity_resolver`` mapping each provider report input to an
    opaque trusted account identifier. Identity is never derived from PAN,
    PDF contents, or filenames, and a missing resolver fails construction.
    ``job_store_factory`` overrides the default ``DatabaseJobStore`` built
    around ``session_factory`` (or the configured application session).
    ``stale_recovery_after`` optionally overrides the scheduler's stale
    RUNNING-job recovery window.
    """
    from datetime import timedelta as _timedelta

    from app.scheduler import DailyCASScheduler, SchedulerConfig

    if not callable(scheduled_identity_resolver):
        raise ValueError(
            "Persistent scheduled processing requires a trusted identity resolver"
        )
    resolved_session_factory = _database_session_factory(session_factory)
    provider = _database_reference_provider(resolved_session_factory, source)
    store_factory = (
        job_store_factory
        if job_store_factory is not None
        else _persistent_job_store_factory(resolved_session_factory)
    )
    scheduler_kwargs = {
        "reports_provider": (
            reports_provider
            if reports_provider is not None
            else LocalSyntheticCASReportsProvider(fixtures)
        ),
        "database_reference_provider": provider,
        "job_store_factory": store_factory,
        "scheduled_identity_resolver": scheduled_identity_resolver,
        "config": config or SchedulerConfig.from_environment(),
    }
    if stale_recovery_after is not None:
        scheduler_kwargs["stale_recovery_after"] = _timedelta(
            seconds=int(stale_recovery_after.total_seconds())
        )
    return DailyCASScheduler(**scheduler_kwargs)

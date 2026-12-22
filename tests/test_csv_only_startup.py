"""Phase 7.1: CSV-only startup decoupled from DATABASE_URL."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

import app.main as api
import app.arbitrage.provider as provider_module
from app.config import settings as app_settings
from app.services.application_service import (
    ReferenceProviderUnavailableError,
    create_reference_provider,
)


REPO_ROOT = Path(__file__).resolve().parents[1]

_CSV_ONLY_IMPORT_PROBE = (
    "import sys\n"
    "import app.main\n"
    "for module in (\n"
    "    'app.db.session', 'app.db.models', 'app.arbitrage.loader',\n"
    "    'app.db.repositories.arbitrage_fund',\n"
    "    'app.services.database_job_store', 'app.db.persistence',\n"
    "):\n"
    "    assert module not in sys.modules, module\n"
    "print('csv-only-import-ok')\n"
)


def test_importing_app_main_never_requires_database_configuration():
    environment = {
        key: value
        for key, value in os.environ.items()
        if key != "DATABASE_URL"
    }
    result = subprocess.run(
        [sys.executable, "-c", _CSV_ONLY_IMPORT_PROBE],
        cwd=str(REPO_ROOT),
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "csv-only-import-ok" in result.stdout


def test_provider_module_import_keeps_database_modules_lazy():
    # Importing the provider module must not pull database models/session;
    # its database imports happen inside the methods only.
    assert not hasattr(provider_module, "get_database_reference_data")
    assert not hasattr(provider_module, "ArbitrageFundRepository")


def test_csv_only_reference_provider_initialization_returns_none(monkeypatch):
    monkeypatch.setattr(app_settings, "ARBITRAGE_REFERENCE_SOURCE", None)
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", None)

    assert create_reference_provider() is None
    assert api.get_reference_provider() is None


def test_configured_database_source_initializes_database_provider(monkeypatch):
    monkeypatch.setattr(app_settings, "ARBITRAGE_REFERENCE_SOURCE", "provider-a")
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", "provider-a")

    provider = create_reference_provider()

    assert provider is not None
    assert provider.source == "provider-a"
    assert callable(provider.get_reference_data)
    assert callable(provider.get_nav_on_or_before)


def test_missing_session_configuration_maps_to_controlled_503(monkeypatch):
    monkeypatch.setattr(app_settings, "ARBITRAGE_REFERENCE_SOURCE", "provider-a")
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", "provider-a")
    # A None entry makes `from app.db.session import SessionLocal` fail with
    # ImportError, simulating unavailable/invalid database configuration.
    monkeypatch.setitem(sys.modules, "app.db.session", None)

    with pytest.raises(ReferenceProviderUnavailableError):
        create_reference_provider()

    with pytest.raises(HTTPException) as route_error:
        api.get_reference_provider()
    assert route_error.value.status_code == 503
    assert route_error.value.detail == "Fund reference data is unavailable or invalid"


def test_database_mode_never_falls_back_to_csv_when_requested(monkeypatch):
    class UnavailableProvider:
        source = "provider-a"

        def get_reference_data(self):
            raise RuntimeError("database reference unavailable")

        def get_nav_on_or_before(self, isin, statement_date, source=None):
            raise AssertionError("NAV lookup must not run after provider failure")

    from app.services import application_service

    def factory():
        return UnavailableProvider()

    service = application_service.CASApplicationService(
        settings=application_service._default_app_settings,
        reference_provider_factory=factory,
        processor=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("processing must not run without reference data")
        ),
    )
    monkeypatch.setattr(
        application_service._default_app_settings,
        "PERSISTENT_UPLOADS_ENABLED",
        False,
    )

    outcome = asyncio.run(
        service.process_upload(pdf_path="unused.pdf", filename="statement.pdf")
    )

    assert outcome.status_code == 503
    assert outcome.detail == "Fund reference data is unavailable or invalid"


def test_deployment_documentation_covers_required_operator_topics():
    document = (REPO_ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
    for token in (
        "PERSISTENT_UPLOADS_ENABLED",
        "ARBITRAGE_REFERENCE_SOURCE",
        "DATABASE_URL",
        "get_trusted_investor_ref_provider",
        "trusted authentication",
        "fail closed",
        "PAN-shaped",
        "password",
        "restart",
        "cas_batch_in_memory_job_store",
        "CSV-only",
    ):
        assert token in document

"""FastAPI integration tests for configured database NAV references."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import app.main as api
from app.config import AppSettings


def _processing_payload():
    return {
        "filename": "statement.pdf",
        "cas_data": {"statement_period": {}, "schemes": []},
        "errors": [],
        "is_valid": True,
        "matching_result": {"matched": [], "unmatched": []},
        "transaction_analysis": None,
        "switch_analysis": None,
    }


class StubReferenceProvider:
    source = "provider-a"

    def __init__(self, records=None, error=None):
        self.records = records or [{"isin": "INF000123456", "nav": 10}]
        self.error = error
        self.lookup_calls = []

    def get_reference_data(self):
        if self.error is not None:
            raise self.error
        return self.records

    def get_nav_on_or_before(self, isin, statement_date, source=None):
        self.lookup_calls.append((isin, statement_date, source))
        return {
            "isin": isin,
            "nav": 10,
            "nav_date": "2026-01-31",
            "source": self.source,
        }


def _override_provider(monkeypatch, provider):
    monkeypatch.setitem(
        api.app.dependency_overrides,
        api.get_reference_provider,
        lambda: provider,
    )


def test_reference_source_configuration_is_optional_and_validated():
    assert AppSettings(ARBITRAGE_REFERENCE_SOURCE=None).ARBITRAGE_REFERENCE_SOURCE is None
    assert (
        AppSettings(ARBITRAGE_REFERENCE_SOURCE=" provider-a ").ARBITRAGE_REFERENCE_SOURCE
        == "provider-a"
    )
    with pytest.raises(ValidationError):
        AppSettings(ARBITRAGE_REFERENCE_SOURCE="   ")


def test_app_settings_ignores_database_url_from_shared_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("ARBITRAGE_REFERENCE_SOURCE", raising=False)
    dotenv_path = tmp_path / "settings.env"
    dotenv_path.write_text(
        "DATABASE_URL=sqlite:///unopened-test-placeholder.db\n"
        "ARBITRAGE_REFERENCE_SOURCE=provider-a\n",
        encoding="utf-8",
    )

    configured = AppSettings(_env_file=dotenv_path)

    assert configured.ARBITRAGE_REFERENCE_SOURCE == "provider-a"
    assert "DATABASE_URL" not in type(configured).model_fields


def test_configured_source_constructs_provider_with_session_factory(monkeypatch):
    session_factory = lambda: pytest.fail("provider construction opened a session")
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", "provider-a")
    monkeypatch.setattr(api, "get_reference_session_factory", lambda: session_factory)

    provider = api.get_reference_provider()

    assert provider is not None
    assert provider.source == "provider-a"
    assert provider._session_factory is session_factory


def test_upload_passes_database_rows_lookup_and_source(
    monkeypatch
):
    provider = StubReferenceProvider()
    _override_provider(monkeypatch, provider)
    captured = {}

    def process(pdf_path, *, filename, password=None, **kwargs):
        captured.update(kwargs)
        return _processing_payload()

    monkeypatch.setattr(api, "process_cas_pdf", process)

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("statement.pdf", b"%PDF-1.4\n", "application/pdf")},
        )

    assert response.status_code == 200, response.text
    assert captured["reference_data"] == provider.records
    assert captured["reference_source"] == "provider-a"
    assert captured["reference_nav_lookup"]("INF000123456", None, "provider-a")["nav"] == 10
    assert provider.lookup_calls[-1] == ("INF000123456", None, "provider-a")


def test_upload_without_configured_provider_preserves_csv_processor_call(monkeypatch):
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", None)
    monkeypatch.setattr(
        api,
        "get_reference_session_factory",
        lambda: pytest.fail("CSV mode loaded the database session factory"),
    )
    captured = {}

    def process(pdf_path, *, filename, password=None, **kwargs):
        captured.update(kwargs)
        return _processing_payload()

    monkeypatch.setattr(api, "process_cas_pdf", process)

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("statement.pdf", b"%PDF-1.4\n", "application/pdf")},
        )

    assert response.status_code == 200, response.text
    assert captured == {}


def test_database_reference_failure_returns_sanitized_503_without_csv_fallback(
    monkeypatch,
):
    provider = StubReferenceProvider(
        error=RuntimeError("private database URL and credentials")
    )
    _override_provider(monkeypatch, provider)

    def csv_fallback_must_not_run():
        pytest.fail("configured database failure fell back to sample CSV")

    def processor_must_not_run(*args, **kwargs):
        pytest.fail("upload processing continued without database reference rows")

    monkeypatch.setattr(api, "load_default_reference_data", csv_fallback_must_not_run)
    monkeypatch.setattr(api, "process_cas_pdf", processor_must_not_run)

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("statement.pdf", b"%PDF-1.4\n", "application/pdf")},
        )

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Fund reference data is unavailable or invalid"
    }
    assert "private database URL" not in response.text


def test_as_of_database_failure_returns_sanitized_reference_error(monkeypatch):
    provider = StubReferenceProvider()

    def unavailable_lookup(isin, statement_date, source=None):
        raise RuntimeError("private database connection detail")

    provider.get_nav_on_or_before = unavailable_lookup
    _override_provider(monkeypatch, provider)

    def process(pdf_path, *, filename, password=None, **kwargs):
        kwargs["reference_nav_lookup"]("INF000123456", None, "provider-a")
        return _processing_payload()

    monkeypatch.setattr(api, "process_cas_pdf", process)

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("statement.pdf", b"%PDF-1.4\n", "application/pdf")},
        )

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Fund reference data is unavailable or invalid"
    }
    assert "private database connection detail" not in response.text


def test_readiness_uses_configured_database_provider(monkeypatch):
    monkeypatch.setenv("CAS_SCHEDULER_ENABLED", "false")
    provider = StubReferenceProvider()
    _override_provider(monkeypatch, provider)

    with TestClient(api.app) as client:
        response = client.get("/ready")

    assert response.status_code == 200
    assert response.json()["checks"]["reference_data"] == "available"


def test_readiness_reports_database_source_unavailable_without_leaking_error(
    monkeypatch,
):
    monkeypatch.setenv("CAS_SCHEDULER_ENABLED", "false")
    provider = StubReferenceProvider(error=RuntimeError("internal database details"))
    _override_provider(monkeypatch, provider)

    with TestClient(api.app) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["detail"]["checks"]["reference_data"] == "unavailable"
    assert "internal database details" not in response.text


@pytest.mark.parametrize(("nav_date", "status"), [
    ("2026-07-01", "DATE_MISMATCH"),
    ("2026-01-31", "STALE_REFERENCE"),
    ("2026-06-30", "DIFFERENCE_FOUND"),
])
def test_upload_maps_nav_observations_without_recommending_switches(
    tmp_path, monkeypatch, nav_date, status
):
    from scripts.make_synthetic_cas import generate_dataset

    pdf = next(path for path, _ in generate_dataset(tmp_path) if path.stem == "cas_demo")
    provider = StubReferenceProvider([{"isin": "INF000CDF001", "nav": 10}])

    def lookup(isin, statement_date, source=None):
        assert statement_date.isoformat() == "2026-06-30"
        assert source == provider.source
        return {"isin": isin, "nav": 10, "nav_date": nav_date, "source": source}

    monkeypatch.setattr(provider, "get_nav_on_or_before", lookup)
    _override_provider(monkeypatch, provider)
    with TestClient(api.app) as client:
        response = client.post("/reports/upload", files={"file": (pdf.name, pdf.read_bytes())})
    assert response.status_code == 200
    data = response.json()
    matched, unmatched = data["schemes"]
    assert matched["match"]["status"] == "MATCHED"
    assert matched["comparison"]["status"] == status
    assert matched["comparison"]["reference_date"] == nav_date
    assert matched["opportunity_analysis"]["enabled"] is False
    assert unmatched["match"]["status"] == "UNMATCHED"
    assert [row["isin"] for row in data["switch_analysis"]["candidates"]] == [unmatched["isin"]]
    if status != "DIFFERENCE_FOUND":
        assert data["warnings"][0]["code"] == status

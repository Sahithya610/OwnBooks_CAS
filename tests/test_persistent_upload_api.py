"""Route integration tests for opt-in persistent CAS uploads."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

import app.main as api
from app.db.models import Job, Report
from app.db.session import Base
from app.services import batch_processor
from app.services.database_job_store import DatabaseJobStore


@pytest.fixture
def upload_session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'persistent-upload-test.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _payload(*, is_complete=None):
    result = {
        "filename": "upload.pdf",
        "cas_data": {"statement_period": {}, "schemes": []},
        "errors": [],
        "is_valid": True,
        "matching_result": {"matched": [], "unmatched": []},
        "transaction_analysis": None,
        "switch_analysis": None,
    }
    if is_complete is not None:
        result["is_complete"] = is_complete
    return result


def _enable_persistent_uploads(monkeypatch, session_factory=None, *, identity="TRUSTED-ACCOUNT-42", stub_reference=True):
    monkeypatch.setattr(api.settings, "PERSISTENT_UPLOADS_ENABLED", True)
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", None)
    if stub_reference:
        monkeypatch.setattr(batch_processor, "load_default_reference_data", lambda: [])
    monkeypatch.setitem(
        api.app.dependency_overrides,
        api.get_trusted_investor_ref_provider,
        lambda: (lambda request: identity) if identity is not None else None,
    )
    if session_factory is not None:
        monkeypatch.setitem(
            api.app.dependency_overrides,
            api.get_database_job_store_factory,
            lambda: lambda: DatabaseJobStore(session_factory),
        )


def _post(client, route="/reports/upload", content=b"%PDF-1.4\napi persistent upload"):
    return client.post(
        route,
        files={"file": ("upload.pdf", content, "application/pdf")},
    )


def test_persistent_v1_upload_creates_job_and_returns_first_report_history(
    upload_session_factory, monkeypatch
):
    _enable_persistent_uploads(monkeypatch, upload_session_factory)
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _payload(is_complete=True),
    )

    with TestClient(api.app) as client:
        response = _post(client)

    assert response.status_code == 200, response.text
    assert response.json()["historical_changes"]["status"] == "FIRST_REPORT"
    with upload_session_factory() as session:
        jobs = list(session.scalars(select(Job)))
        assert len(jobs) == 1
        assert jobs[0].status == "COMPLETED"
        assert jobs[0].report.investor_ref == "TRUSTED-ACCOUNT-42"
        assert jobs[0].result.result_json["historical_changes"]["status"] == "FIRST_REPORT"


def test_persistent_v2_upload_returns_persisted_historical_comparison(
    upload_session_factory, monkeypatch
):
    _enable_persistent_uploads(monkeypatch, upload_session_factory)
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _payload(is_complete=False),
    )

    with TestClient(api.app) as client:
        response = _post(client, "/v2/reports/upload")

    assert response.status_code == 200, response.text
    assert response.json()["historical_changes"]["status"] == "INCOMPLETE"
    assert "cas_data" not in response.json()


def test_compared_historical_result_is_returned_by_v2_route(monkeypatch):
    _enable_persistent_uploads(monkeypatch, session_factory=lambda: None)
    result = _payload()
    result["historical_changes"] = {
        "status": "COMPARED",
        "current_report_id": "current-report",
        "previous_report_id": "previous-report",
        "changes": [],
        "warnings": [],
    }
    monkeypatch.setattr(
        api,
        "process_cas_batch",
        lambda *args, **kwargs: {
            "results": [{"status": "success", "result": result}],
            "summary": {},
        },
    )

    with TestClient(api.app) as client:
        response = _post(client, "/v2/reports/upload")

    assert response.status_code == 200, response.text
    assert response.json()["historical_changes"]["status"] == "COMPARED"
    assert response.json()["historical_changes"]["previous_report_id"] == "previous-report"


def test_persistent_duplicate_returns_stored_result_without_reprocessing(
    upload_session_factory, monkeypatch
):
    _enable_persistent_uploads(monkeypatch, upload_session_factory)
    process_calls = []

    def process(*args, **kwargs):
        process_calls.append(True)
        return _payload(is_complete=True)

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    content = b"%PDF-1.4\nidentical request"
    with TestClient(api.app) as client:
        first = _post(client, content=content)
        second = _post(client, content=content)

    assert first.status_code == second.status_code == 200
    assert first.json()["historical_changes"]["status"] == "FIRST_REPORT"
    assert second.json()["historical_changes"]["status"] == "FIRST_REPORT"
    assert process_calls == [True]
    with upload_session_factory() as session:
        assert session.scalar(select(func.count(Report.id))) == 1
        assert session.scalar(select(func.count(Job.id))) == 1


@pytest.mark.parametrize("identity", [None, "   ", "ABCDE1234F"])
def test_missing_or_invalid_identity_fails_before_job_store_creation(
    monkeypatch, identity
):
    _enable_persistent_uploads(monkeypatch, identity=identity)
    factory_calls = []
    monkeypatch.setitem(
        api.app.dependency_overrides,
        api.get_database_job_store_factory,
        lambda: lambda: factory_calls.append(True),
    )
    monkeypatch.setattr(
        api,
        "process_cas_batch",
        lambda *args, **kwargs: pytest.fail("batch processing ran without trusted identity"),
    )
    monkeypatch.setattr(
        api,
        "process_cas_pdf",
        lambda *args, **kwargs: pytest.fail("direct processing fallback was used"),
    )

    with TestClient(api.app) as client:
        response = _post(client)

    assert response.status_code == 503
    assert response.json() == {"detail": "The request could not be processed"}
    assert factory_calls == []


def test_identity_provider_failure_fails_closed(monkeypatch):
    _enable_persistent_uploads(monkeypatch)
    factory_calls = []

    def unavailable_identity(request):
        raise RuntimeError("internal identity-provider detail")

    monkeypatch.setitem(
        api.app.dependency_overrides,
        api.get_trusted_investor_ref_provider,
        lambda: unavailable_identity,
    )
    monkeypatch.setitem(
        api.app.dependency_overrides,
        api.get_database_job_store_factory,
        lambda: lambda: factory_calls.append(True),
    )

    with TestClient(api.app) as client:
        response = _post(client)

    assert response.status_code == 503
    assert "internal identity-provider detail" not in response.text
    assert factory_calls == []


@pytest.mark.parametrize(
    ("route_status", "error_code", "expected_status"),
    [
        ("in_progress", "job_already_running", 409),
        ("failed", "job_not_claimable", 409),
        ("failed", "invalid_cas", 422),
        ("failed", "job_store_error", 503),
    ],
)
def test_persistent_batch_outcomes_are_not_reported_as_success(
    monkeypatch, route_status, error_code, expected_status
):
    _enable_persistent_uploads(monkeypatch, session_factory=lambda: None)
    monkeypatch.setattr(
        api,
        "process_cas_batch",
        lambda *args, **kwargs: {
            "results": [{
                "status": route_status,
                "result": None,
                "error": {"code": error_code, "message": "internal detail must not escape"},
            }],
            "summary": {},
        },
    )

    with TestClient(api.app) as client:
        response = _post(client)

    assert response.status_code == expected_status
    assert "internal detail" not in response.text


def test_persistent_batch_forwards_optional_nav_provider_and_identity(monkeypatch):
    _enable_persistent_uploads(monkeypatch, session_factory=lambda: None)
    provider = object()
    monkeypatch.setitem(
        api.app.dependency_overrides,
        api.get_reference_provider,
        lambda: provider,
    )
    captured = {}

    def batch(reports, **kwargs):
        captured["reports"] = reports
        captured.update(kwargs)
        return {"results": [{"status": "success", "result": _payload()}]}

    monkeypatch.setattr(api, "process_cas_batch", batch)
    with TestClient(api.app) as client:
        response = _post(client)

    assert response.status_code == 200, response.text
    assert captured["database_reference_provider"] is provider
    assert captured["job_store"] is not None
    report_values = captured["report_values_provider"](
        captured["reports"][0], "f" * 64
    )
    assert report_values == {
        "filename": "upload.pdf",
        "file_hash": "f" * 64,
        "investor_ref": "TRUSTED-ACCOUNT-42",
    }


def test_persistent_upload_without_nav_provider_still_uses_database_jobs(monkeypatch):
    _enable_persistent_uploads(monkeypatch, session_factory=lambda: None)
    captured = {}

    def batch(reports, **kwargs):
        captured.update(kwargs)
        return {"results": [{"status": "success", "result": _payload()}]}

    monkeypatch.setattr(api, "process_cas_batch", batch)
    with TestClient(api.app) as client:
        response = _post(client)

    assert response.status_code == 200, response.text
    assert captured["database_reference_provider"] is None
    assert captured["job_store"] is not None


def test_config_persistent_upload_setting_is_opt_in():
    from app.config import AppSettings

    assert AppSettings(_env_file=None).PERSISTENT_UPLOADS_ENABLED is False
    assert (
        AppSettings(_env_file=None, PERSISTENT_UPLOADS_ENABLED=True)
        .PERSISTENT_UPLOADS_ENABLED
        is True
    )


def test_real_pdf_persists_once_across_upload_versions(
    tmp_path, upload_session_factory, monkeypatch
):
    from scripts.make_synthetic_cas import generate_dataset
    from app.db.models import Holding, Transaction

    _enable_persistent_uploads(monkeypatch, upload_session_factory, stub_reference=False)
    content = next(pdf for pdf, _ in generate_dataset(tmp_path) if pdf.stem == "cas_demo").read_bytes()
    with TestClient(api.app) as client:
        first = _post(client, content=content)
        repeat = _post(client, "/v2/reports/upload", content)
    assert first.status_code == repeat.status_code == 200
    assert first.json()["historical_changes"]["status"] == "FIRST_REPORT"
    assert first.json()["cas_data"]["pan"] is None
    with upload_session_factory() as session:
        job = session.scalars(select(Job)).one()
        assert job.status == "COMPLETED"
        assert job.attempts == 1
        assert job.result.result_json["cas_data"]["pan"] is None
        assert session.scalar(select(func.count(Report.id))) == 1
        assert session.scalar(select(func.count(Holding.id))) > 0
        assert session.scalar(select(func.count(Transaction.id))) > 0

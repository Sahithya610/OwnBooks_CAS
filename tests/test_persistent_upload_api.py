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


def test_persistent_upload_creates_job_and_returns_first_report_history(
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


def test_persistent_incomplete_upload_returns_persisted_historical_comparison(
    upload_session_factory, monkeypatch
):
    _enable_persistent_uploads(monkeypatch, upload_session_factory)
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _payload(is_complete=False),
    )

    with TestClient(api.app) as client:
        response = _post(client)

    assert response.status_code == 200, response.text
    assert response.json()["historical_changes"]["status"] == "INCOMPLETE"
    assert "cas_data" not in response.json()


def test_compared_historical_result_is_returned_by_upload_route(monkeypatch):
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
        response = _post(client)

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


@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize("failure", ["missing_rows", "timeout", "malformed", "wrong_isin", "wrong_source"])
def test_configured_reference_failures_never_fall_back_or_publish_a_match(
    upload_session_factory, monkeypatch, persistent, failure
):
    from pathlib import Path
    from app.db.models import Result

    class Provider:
        source = "provider-a"

        def get_reference_data(self):
            if failure == "missing_rows":
                return None
            return [{"isin": " inf000cdf001 ", "nav": 125.5}]

        def get_nav_on_or_before(self, isin, statement_date, source):
            if failure == "timeout":
                raise TimeoutError("private provider detail")
            if failure == "malformed":
                return "private provider detail"
            return {
                "isin": "INF000CDF002" if failure == "wrong_isin" else isin,
                "source": "other" if failure == "wrong_source" else source,
                "nav": 125.5,
                "nav_date": statement_date,
            }

    if persistent:
        _enable_persistent_uploads(monkeypatch, upload_session_factory, stub_reference=False)
    monkeypatch.setitem(api.app.dependency_overrides, api.get_reference_provider, Provider)
    pdf = Path(__file__).resolve().parents[1] / "data" / "synthetic_cas" / "cas_demo.pdf"
    with TestClient(api.app) as client:
        response = _post(client, content=pdf.read_bytes())
    assert response.status_code == 503
    assert "private provider detail" not in response.text
    with upload_session_factory() as session:
        assert session.scalar(select(func.count(Result.id))) == 0


def test_real_pdf_persists_once_on_repeated_upload(
    tmp_path, upload_session_factory, monkeypatch
):
    from scripts.make_synthetic_cas import generate_dataset
    from app.db.models import Holding, Transaction

    _enable_persistent_uploads(monkeypatch, upload_session_factory, stub_reference=False)
    content = next(pdf for pdf, _ in generate_dataset(tmp_path) if pdf.stem == "cas_demo").read_bytes()
    with TestClient(api.app) as client:
        first = _post(client, content=content)
        repeat = _post(client, content=content)
    assert first.status_code == repeat.status_code == 200
    assert first.json()["historical_changes"]["status"] == "FIRST_REPORT"
    assert "cas_data" not in first.json()
    assert first.json() == repeat.json()
    assert first.json()["investor_ref"] == "TRUSTED-ACCOUNT-42"
    with upload_session_factory() as session:
        job = session.scalars(select(Job)).one()
        assert job.status == "COMPLETED"
        assert job.attempts == 1
        assert first.json()["processing_id"] == str(job.id)
        assert first.json()["report_id"] == str(job.report_id)
        assert job.result.result_json["cas_data"]["pan"] is None
        assert session.scalar(select(func.count(Report.id))) == 1
        assert session.scalar(select(func.count(Holding.id))) > 0
        assert session.scalar(select(func.count(Transaction.id))) > 0


def test_upload_history_scoped_to_authenticated_account(
    tmp_path, upload_session_factory, monkeypatch
):
    from scripts.make_synthetic_cas import generate_dataset

    pdfs = {path.stem: path.read_bytes() for path, _ in generate_dataset(tmp_path)}
    with TestClient(api.app) as client:
        def upload(account, fixture):
            _enable_persistent_uploads(
                monkeypatch, upload_session_factory, identity=account, stub_reference=False
            )
            response = _post(client, content=pdfs[fixture])
            assert response.status_code == 200, response.text
            return response.json()

        first = upload("ACCOUNT-A", "cas_demo")
        other = upload("ACCOUNT-B", "cas_demo")
        latest = upload("ACCOUNT-A", "cas_opening_balance")
    assert first["report_id"] != other["report_id"]
    assert other["historical_changes"]["status"] == "FIRST_REPORT"
    assert latest["historical_changes"]["status"] == "COMPARED"
    assert latest["historical_changes"]["previous_report_id"] == first["report_id"]


def test_upload_rolls_back_partial_snapshot_and_retries(
    tmp_path, upload_session_factory, monkeypatch
):
    from app.db.models import Holding, Result, Transaction
    from app.db.repositories.result import ResultRepository
    from scripts.make_synthetic_cas import generate_dataset

    _enable_persistent_uploads(monkeypatch, upload_session_factory, stub_reference=False)
    content = next(p for p, _ in generate_dataset(tmp_path) if p.stem == "cas_demo").read_bytes()

    def reject(*args, **kwargs):
        raise RuntimeError("private database detail")

    with TestClient(api.app) as client:
        with monkeypatch.context() as patch:
            patch.setattr(ResultRepository, "create", reject)
            failure = _post(client, content=content)
        assert failure.status_code == 500
        assert "private database detail" not in failure.text
        with upload_session_factory() as session:
            job = session.scalars(select(Job)).one()
            assert job.status == "FAILED"
            assert job.error_code == "PERSISTENCE_FAILED"
            for model in (Holding, Transaction, Result):
                assert session.scalar(select(func.count(model.id))) == 0
            report_id = str(job.report_id)
        retry = _post(client, content=content)
        assert retry.status_code == 200
        assert retry.json()["report_id"] == report_id
    with upload_session_factory() as session:
        assert session.scalar(select(func.count(Report.id))) == 1
        completed = session.scalars(select(Job)).one()
        assert completed.attempts == 2
        assert completed.status == "COMPLETED"
        assert completed.error_code is None
        assert completed.error_message is None

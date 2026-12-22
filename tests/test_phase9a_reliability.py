"""Phase 9A reliability tests: upload cleanup, persistence rollback, historical
comparison failure, and scheduler identity-resolver observability."""

import hashlib
import logging
import os
import threading
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

import app.main as api
from app.db.models import Holding, Job, Report, Result, Transaction
from app.db.persistence import PersistenceAdapter
from app.db.repositories.result import ResultRepository
from app.db.session import Base
from app.scheduler import DailyCASScheduler, SchedulerConfig, SchedulerExecutionInProgress
from app.services import batch_processor
from app.services.database_job_store import DatabaseJobStore


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def _session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'phase9a.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _provider():
    class Provider:
        source = "provider-a"

        def get_reference_data(self):
            return []

        def get_nav_on_or_before(self, isin, statement_date, source=None):
            return None

    return Provider()


class _RecoveryOnlyJobStore:
    """Small contract-compatible scheduler dependency for identity tests."""

    def recover_stale_jobs(self, stale_after):
        return 0


def _ok_result(filename="job.pdf"):
    return {
        "filename": filename,
        "cas_data": {
            "statement_period": {"start": "2026-01-01", "end": "2026-06-30"},
            "schemes": [{
                "amc": "Example AMC",
                "scheme_name": "Example Fund",
                "isin": "INF000000001",
                "folio": "FOL-1",
                "opening_units": 10.0,
                "closing_units": 12.0,
                "nav": 20.0,
                "valuation": 240.0,
                "transactions": [{
                    "date": "2026-02-15",
                    "type": "Purchase",
                    "amount": 40.0,
                    "units": 2.0,
                    "nav": 20.0,
                }],
            }],
        },
        "errors": [],
        "is_valid": True,
        "is_complete": True,
        "matching_result": {"matched_count": 1, "unmatched_count": 0},
        "transaction_analysis": {},
        "switch_analysis": {},
    }


def _report_values(report, file_hash):
    return {
        "filename": report["filename"],
        "file_hash": file_hash,
        "investor_ref": "OPAQUE-PHASE9A-INVESTOR",
    }


# ---------------------------------------------------------------------------
# 1. Temporary-file cleanup after upload failures
# ---------------------------------------------------------------------------


def test_temp_file_is_deleted_after_413_mid_stream(monkeypatch):
    """Oversized upload must not leave a partial temp file on disk."""
    monkeypatch.setattr(
        api.settings, "PERSISTENT_UPLOADS_ENABLED", False
    )
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", None)

    created_paths = []
    real_open = open

    def recording_open(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and str(path).endswith(".pdf"):
            created_paths.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", recording_open)

    max_size = api.get_max_pdf_upload_size_bytes()
    oversized = b"%PDF-1.4\n" + b"x" * (max_size + 1)

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("big.pdf", oversized, "application/pdf")},
        )

    assert response.status_code == 413
    for path in created_paths:
        assert not os.path.exists(path), f"Temp file not cleaned up: {path}"


def test_temp_file_is_deleted_after_empty_pdf_error(monkeypatch):
    monkeypatch.setattr(api.settings, "PERSISTENT_UPLOADS_ENABLED", False)
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", None)

    created_paths = []
    real_open = open

    def recording_open(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and str(path).endswith(".pdf"):
            created_paths.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", recording_open)

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("empty.pdf", b"", "application/pdf")},
        )

    assert response.status_code == 400
    for path in created_paths:
        assert not os.path.exists(path)


def test_temp_file_is_deleted_after_bad_pdf_header(monkeypatch):
    monkeypatch.setattr(api.settings, "PERSISTENT_UPLOADS_ENABLED", False)
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", None)

    created_paths = []
    real_open = open

    def recording_open(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and str(path).endswith(".pdf"):
            created_paths.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", recording_open)

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("notapdf.pdf", b"ZIP content here", "application/pdf")},
        )

    assert response.status_code == 400
    for path in created_paths:
        assert not os.path.exists(path)


def test_temp_file_is_deleted_after_processing_error(monkeypatch, tmp_path):
    from app.services import cas_processor

    monkeypatch.setattr(api.settings, "PERSISTENT_UPLOADS_ENABLED", False)
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", None)

    def raising_processor(path, filename, **kwargs):
        raise cas_processor.EmptyPDFTextError("controlled processing failure")

    monkeypatch.setattr(cas_processor, "process_cas_pdf", raising_processor)

    created_paths = []
    real_open = open

    def recording_open(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and str(path).endswith(".pdf"):
            created_paths.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", recording_open)

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("statement.pdf", b"%PDF-1.4\ncontent", "application/pdf")},
        )

    assert response.status_code == 400
    for path in created_paths:
        assert not os.path.exists(path)


# ---------------------------------------------------------------------------
# 2. Mid-loop multi-scheme persistence rollback
# ---------------------------------------------------------------------------


def test_mid_loop_scheme_failure_rolls_back_all_persisted_holdings(
    _session_factory, monkeypatch
):
    """A failing scheme mid-loop must leave no holdings, transactions or results."""

    def process(*args, **kwargs):
        result = _ok_result()
        result["cas_data"]["schemes"] = [
            result["cas_data"]["schemes"][0],
            {"scheme_name": "Missing AMC"},
        ]
        return result

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    store = DatabaseJobStore(_session_factory)

    response = batch_processor.process_cas_batch(
        [{"filename": "multi.pdf", "pdf_bytes": b"multi scheme pdf"}],
        reference_data=[],
        job_store=store,
        report_values_provider=_report_values,
    )

    row = response["results"][0]
    assert row["status"] == "failed"
    with _session_factory() as session:
        job = session.get(Job, UUID(row["job"]["job_id"]))
        assert job.status == "FAILED"
        assert session.scalar(select(func.count(Holding.id))) == 0
        assert session.scalar(select(func.count(Transaction.id))) == 0
        assert session.scalar(select(func.count(Result.id))) == 0


# ---------------------------------------------------------------------------
# 3. Historical comparison failure leaves job FAILED not RUNNING
# ---------------------------------------------------------------------------


def test_historical_comparison_failure_marks_job_failed_not_running(
    _session_factory, monkeypatch
):
    """A comparison error must result in a FAILED job, never a stuck RUNNING job."""
    from app.changes.service import HistoricalComparisonService

    monkeypatch.setattr(batch_processor, "process_cas_pdf", lambda *a, **k: _ok_result())
    call_count = []

    def failing_compare(self, report_id, investor_ref):
        call_count.append(True)
        raise RuntimeError("controlled comparison failure")

    monkeypatch.setattr(HistoricalComparisonService, "compare_report", failing_compare)
    store = DatabaseJobStore(_session_factory)

    response = batch_processor.process_cas_batch(
        [{"filename": "compare-fail.pdf", "pdf_bytes": b"comparison failure bytes"}],
        reference_data=[],
        job_store=store,
        report_values_provider=_report_values,
    )

    assert call_count == [True]
    assert response["summary"]["successful_reports"] == 0
    assert response["summary"]["failed_reports"] == 1
    assert response["results"][0]["job"]["status"] == "FAILED"
    assert "controlled comparison failure" not in str(response)
    row = response["results"][0]
    assert row["status"] == "failed"
    assert row["error"]["code"] == "processing_error"
    with _session_factory() as session:
        job = session.get(Job, UUID(row["job"]["job_id"]))
        assert job.status == "FAILED", (
            f"Job must be FAILED not {job.status!r}; a stuck RUNNING job is a reliability defect"
        )
        assert job.error_code == "PERSISTENCE_FAILED"
        assert session.scalar(select(func.count(Result.id))) == 0
        assert session.scalar(select(func.count(Holding.id))) == 0


def test_comparison_failure_job_is_retryable(
    _session_factory, monkeypatch
):
    from app.changes.service import HistoricalComparisonService

    calls = []
    fail_once = [True]
    original_compare = HistoricalComparisonService.compare_report

    def process(*args, **kwargs):
        calls.append(True)
        return _ok_result()

    def compare_failing_then_ok(self, report_id, investor_ref):
        if fail_once:
            fail_once.pop()
            raise RuntimeError("transient comparison failure")
        return original_compare(self, report_id, investor_ref)

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    monkeypatch.setattr(HistoricalComparisonService, "compare_report", compare_failing_then_ok)
    store = DatabaseJobStore(_session_factory)
    report = {"filename": "retry-compare.pdf", "pdf_bytes": b"retry comparison bytes"}

    first = batch_processor.process_cas_batch(
        [report], reference_data=[], job_store=store, report_values_provider=_report_values
    )
    second = batch_processor.process_cas_batch(
        [report], reference_data=[], job_store=store, report_values_provider=_report_values
    )

    assert first["results"][0]["status"] == "failed"
    assert second["results"][0]["status"] == "success"
    assert second["results"][0]["job"]["attempts"] == 2
    assert calls == [True, True]
    with _session_factory() as session:
        job = session.get(Job, UUID(second["results"][0]["job"]["job_id"]))
        assert job.status == "COMPLETED"
        assert job.result.result_json["historical_changes"]["status"] == "FIRST_REPORT"


# ---------------------------------------------------------------------------
# 4. Scheduler identity resolver observability and privacy
# ---------------------------------------------------------------------------


def test_scheduler_resolver_failure_logs_event_name_not_exception_message(caplog):
    sensitive_detail = "internal account-database connection detail for PAN=ABCDE1234F"

    def resolver(report):
        raise RuntimeError(sensitive_detail)

    scheduler = DailyCASScheduler(
        reports_provider=lambda: [{"filename": "log.pdf", "pdf_bytes": b"log bytes"}],
        reference_data_provider=lambda: [],
        database_reference_provider=_provider(),
        config=SchedulerConfig(),
        job_store_factory=_RecoveryOnlyJobStore,
        scheduled_identity_resolver=resolver,
    )

    with caplog.at_level(logging.ERROR):
        with pytest.raises(RuntimeError, match="trusted investor identity"):
            scheduler.run_now()

    events = [getattr(record, "event", None) for record in caplog.records]
    assert "cas_scheduler_identity_resolver_failed" in events
    assert sensitive_detail not in caplog.text
    assert "ABCDE1234F" not in caplog.text
    assert "PAN" not in caplog.text


def test_scheduler_invalid_identity_logs_nothing_before_failing_closed(caplog):
    """An invalid (but non-raising) resolver must not log before failing closed."""
    scheduler = DailyCASScheduler(
        reports_provider=lambda: [{"filename": "pan.pdf", "pdf_bytes": b"pan bytes"}],
        reference_data_provider=lambda: [],
        database_reference_provider=_provider(),
        config=SchedulerConfig(),
        job_store_factory=_RecoveryOnlyJobStore,
        scheduled_identity_resolver=lambda report: "ABCDE1234F",
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RuntimeError, match="trusted investor identity"):
            scheduler.run_now()

    for record in caplog.records:
        assert "ABCDE1234F" not in record.getMessage()


# ---------------------------------------------------------------------------
# 5. DatabaseJobStore._transaction rollback safety
# ---------------------------------------------------------------------------


def test_transaction_contextmanager_calls_rollback_on_exception(
    _session_factory, monkeypatch
):
    """An exception inside _transaction must trigger rollback before close."""
    rolled_back = []
    real_session_factory = _session_factory
    from sqlalchemy.orm import Session as SQLASession

    real_rb = SQLASession.rollback

    def recording_rollback(self):
        rolled_back.append(True)
        return real_rb(self)

    monkeypatch.setattr(SQLASession, "rollback", recording_rollback)
    store = DatabaseJobStore(real_session_factory)

    with pytest.raises(RuntimeError, match="controlled rollback test"):
        with store._transaction():
            raise RuntimeError("controlled rollback test")

    assert rolled_back, "Session.rollback must be called after an exception in _transaction"


# ---------------------------------------------------------------------------
# 6. Stale-job recovery: DocumentJobStore.recover_stale_jobs contract
# ---------------------------------------------------------------------------


def test_recover_stale_jobs_returns_count_and_accepts_valid_window(
    _session_factory,
):
    store = DatabaseJobStore(_session_factory)
    recovered = store.recover_stale_jobs(timedelta(hours=1))
    assert recovered == 0

    with pytest.raises(ValueError, match="stale_after"):
        store.recover_stale_jobs(timedelta(0))

    with pytest.raises(ValueError, match="stale_after"):
        store.recover_stale_jobs(timedelta(seconds=-1))

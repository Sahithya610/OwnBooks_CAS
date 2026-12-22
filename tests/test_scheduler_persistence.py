"""Phase 8 tests: persistent scheduled processing integration."""

import hashlib
import logging
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.db.models import Holding, Job, Report, Result
from app.db.session import Base
from app.scheduler import DailyCASScheduler, SchedulerConfig, SchedulerExecutionInProgress
from app.services import batch_processor
from app.services.daily_cas_workflow import (
    build_database_daily_scheduler,
    build_local_daily_scheduler,
    build_persistent_daily_scheduler,
)
from app.services.database_job_store import DatabaseJobStore
from scripts.make_synthetic_cas import PASSWORD


@pytest.fixture
def scheduler_session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'scheduler-persistence.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _processing_result(filename="scheduled.pdf", *, valid=True, complete=True):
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
        "errors": [] if valid else ["CAS validation failed"],
        "is_valid": valid,
        # Phase 5 completeness contract: invalid processing results are never
        # complete, regardless of any structural completeness flag.
        "is_complete": bool(valid and complete),
        "matching_result": {"matched_count": 1, "unmatched_count": 0},
        "transaction_analysis": {},
        "switch_analysis": {},
    }


def _provider():
    class Provider:
        source = "provider-a"

        def get_reference_data(self):
            return []

        def get_nav_on_or_before(self, isin, statement_date, source=None):
            return None

    return Provider()


def _persistent_scheduler(
    session_factory,
    *,
    resolver=None,
    reports=None,
    store_factory=None,
    batch=None,
    stale_recovery_after=None,
):
    kwargs = {}
    if stale_recovery_after is not None:
        kwargs["stale_recovery_after"] = stale_recovery_after
    return DailyCASScheduler(
        reports_provider=(lambda: reports) if reports is not None else (lambda: []),
        reference_data_provider=(lambda: []),
        database_reference_provider=_provider(),
        config=SchedulerConfig(),
        batch_processor=batch or batch_processor.process_cas_batch,
        job_store_factory=(
            store_factory
            if store_factory is not None
            else (lambda: DatabaseJobStore(session_factory))
        ),
        scheduled_identity_resolver=(
            resolver
            if resolver is not None
            else (lambda report: "OPAQUE-SCHED-INVESTOR")
        ),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 1, 2, 14: builders, provider forwarding, configuration validation
# ---------------------------------------------------------------------------


def test_database_daily_scheduler_builder_keeps_nonpersistent_behaviour(
    scheduler_session_factory,
):
    scheduler = build_database_daily_scheduler(
        session_factory=scheduler_session_factory,
        source="provider-a",
        reports_provider=lambda: [],
    )

    assert scheduler.database_reference_provider.source == "provider-a"
    assert scheduler.job_store_factory is None
    assert scheduler.scheduled_identity_resolver is None


def test_local_daily_scheduler_builder_keeps_csv_behaviour():
    # The CSV builder's established contract accepts only config/fixtures and
    # always installs the local synthetic reports provider; it has never
    # accepted a reports_provider override.
    scheduler = build_local_daily_scheduler()

    assert callable(scheduler.reports_provider)
    assert scheduler.reference_data_provider is not None
    assert scheduler.database_reference_provider is None
    assert scheduler.job_store_factory is None
    assert scheduler.scheduled_identity_resolver is None
    assert scheduler.batch_processor is batch_processor.process_cas_batch


def test_persistent_daily_scheduler_builder_requires_trusted_identity(
    scheduler_session_factory,
):
    with pytest.raises(ValueError, match="identity resolver"):
        build_persistent_daily_scheduler(
            session_factory=scheduler_session_factory,
            source="provider-a",
            reports_provider=lambda: [],
        )


def test_persistent_daily_scheduler_builder_wires_store_and_identity(
    scheduler_session_factory,
):
    scheduler = build_persistent_daily_scheduler(
        session_factory=scheduler_session_factory,
        source="provider-a",
        reports_provider=lambda: [],
        scheduled_identity_resolver=lambda report: "OPAQUE-SCHED-A",
    )

    assert scheduler.database_reference_provider.source == "provider-a"
    assert callable(scheduler.job_store_factory)
    assert isinstance(scheduler.job_store_factory(), DatabaseJobStore)
    assert callable(scheduler.scheduled_identity_resolver)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"job_store_factory": lambda: object()}, "identity resolver"),
        ({"scheduled_identity_resolver": lambda report: "REF"}, "job_store_factory"),
        (
            {
                "job_store_factory": "bad",
                "scheduled_identity_resolver": lambda report: "REF",
            },
            "job_store_factory",
        ),
        (
            {
                "job_store_factory": lambda: object(),
                "scheduled_identity_resolver": "bad",
            },
            "scheduled_identity_resolver",
        ),
        (
            {
                "job_store_factory": lambda: object(),
                "scheduled_identity_resolver": lambda report: "REF",
                "stale_recovery_after": timedelta(0),
            },
            "stale_recovery_after",
        ),
    ],
)
def test_scheduler_validates_persistent_configuration(kwargs, match):
    with pytest.raises((TypeError, ValueError), match=match):
        DailyCASScheduler(
            reports_provider=lambda: [],
            reference_data_provider=lambda: [],
            database_reference_provider=_provider(),
            config=SchedulerConfig(),
            **kwargs,
        )


def test_database_provider_is_forwarded_to_batch_processor():
    provider = _provider()
    captured = {}

    def batch(reports, **kwargs):
        captured.update(kwargs)
        return {"results": [], "summary": {}}

    scheduler = DailyCASScheduler(
        reports_provider=lambda: [],
        database_reference_provider=provider,
        config=SchedulerConfig(),
        batch_processor=batch,
    )
    scheduler.run_now()

    assert captured["database_reference_provider"] is provider
    assert "job_store" not in captured
    assert "report_values_provider" not in captured


# ---------------------------------------------------------------------------
# 3, 11, 12: durable jobs, persistence, historical comparison
# ---------------------------------------------------------------------------


def test_persistent_scheduled_run_persists_jobs_reports_and_history(
    scheduler_session_factory, monkeypatch
):
    reports = [{"filename": "scheduled.pdf", "pdf_bytes": b"scheduled pdf bytes"}]
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _processing_result(),
    )
    scheduler = _persistent_scheduler(
        scheduler_session_factory,
        resolver=lambda report: "OPAQUE-SCHED-INVESTOR",
        reports=reports,
    )

    result = scheduler.run_now()

    row = result["results"][0]
    assert row["status"] == "success"
    assert row["job"]["database_status"] == "COMPLETED"
    job_id = UUID(row["job"]["job_id"])
    report_id = UUID(row["job"]["report_id"])
    with scheduler_session_factory() as session:
        job = session.get(Job, job_id)
        assert job.status == "COMPLETED"
        assert job.report_id == report_id
        assert job.report.investor_ref == "OPAQUE-SCHED-INVESTOR"
        assert job.result.result_json["historical_changes"]["status"] == "FIRST_REPORT"
        assert job.result.result_json["is_complete"] is True
        holding = session.scalar(select(Holding))
        assert holding.report_id == report_id
        assert holding.folio_hash == hashlib.sha256(b"FOL-1").hexdigest()
        assert holding.closing_units == Decimal("12.000000")
        assert session.scalar(select(func.count(Result.id))) == 1


def test_persistent_scheduled_run_seeds_compared_history(
    scheduler_session_factory, monkeypatch
):
    reports = [{"filename": "second.pdf", "pdf_bytes": b"second scheduled bytes"}]
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _processing_result(),
    )
    now = datetime.now(timezone.utc)
    with scheduler_session_factory() as session:
        previous_report = Report(
            file_hash="a" * 64,
            filename="previous-scheduled.pdf",
            investor_ref="OPAQUE-SCHED-INVESTOR",
            received_at=now - timedelta(days=1),
        )
        session.add(previous_report)
        session.flush()
        previous_job = Job(
            report_id=previous_report.id,
            status="COMPLETED",
            finished_at=now - timedelta(days=1),
        )
        session.add(previous_job)
        session.flush()
        session.add(Result(
            job_id=previous_job.id,
            result_json={"is_complete": True},
        ))
        session.add(Holding(
            report_id=previous_report.id,
            amc="Example AMC",
            scheme_name="Example Fund",
            isin="INF000000001",
            folio_hash=hashlib.sha256(b"FOL-1").hexdigest(),
            closing_units=Decimal("10.000000"),
            closing_nav=Decimal("19.000000"),
            valuation=Decimal("190.00"),
        ))
        previous_report_id = previous_report.id
        session.commit()

    scheduler = _persistent_scheduler(
        scheduler_session_factory,
        resolver=lambda report: "OPAQUE-SCHED-INVESTOR",
        reports=reports,
    )
    result = scheduler.run_now()

    historical = result["results"][0]["result"]["historical_changes"]
    assert historical["status"] == "COMPARED"
    assert UUID(historical["previous_report_id"]) == previous_report_id
    assert {change["change_type"] for change in historical["changes"]} >= {
        "UNITS_INCREASED"
    }


# ---------------------------------------------------------------------------
# 4, 5: trusted identity validation and fail-closed behaviour
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("identity", [None, "", "   ", "ABCDE1234F", "acct-abcde1234f", "bad\x00id", "x" * 101, 42])
def test_invalid_scheduled_identity_fails_closed_before_job_creation(
    scheduler_session_factory, monkeypatch, identity
):
    reports = [{"filename": "unmapped.pdf", "pdf_bytes": b"unmapped bytes"}]
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: pytest.fail("processing must not run without identity"),
    )
    scheduler = _persistent_scheduler(
        scheduler_session_factory,
        resolver=lambda report: identity,
        reports=reports,
    )

    with pytest.raises(RuntimeError, match="trusted investor identity"):
        scheduler.run_now()

    with scheduler_session_factory() as session:
        assert session.scalar(select(func.count(Report.id))) == 0
        assert session.scalar(select(func.count(Job.id))) == 0


def test_identity_resolver_failure_fails_closed(scheduler_session_factory):
    def resolver(report):
        raise RuntimeError("internal account-mapping detail")

    scheduler = _persistent_scheduler(
        scheduler_session_factory,
        resolver=resolver,
        reports=[{"filename": "broken.pdf", "pdf_bytes": b"broken bytes"}],
    )

    with pytest.raises(RuntimeError, match="trusted investor identity"):
        scheduler.run_now()


def test_scheduled_report_identity_metadata_is_passed_to_batch(
    scheduler_session_factory,
):
    captured = {}

    def batch(reports, **kwargs):
        captured["reports"] = reports
        captured["values"] = kwargs["report_values_provider"](
            reports[0], "f" * 64
        )
        return {"results": [], "summary": {}}

    reports = [{"filename": "mapped.pdf", "pdf_bytes": b"mapped bytes"}]
    scheduler = _persistent_scheduler(
        scheduler_session_factory,
        resolver=lambda report: "OPAQUE-SCHED-B",
        reports=reports,
        batch=batch,
    )
    scheduler.run_now()

    assert captured["reports"] is reports
    assert captured["values"] == {
        "filename": "mapped.pdf",
        "file_hash": "f" * 64,
        "investor_ref": "OPAQUE-SCHED-B",
    }


# ---------------------------------------------------------------------------
# 6, 7, 8, 9: duplicates, concurrency, recovery, fencing
# ---------------------------------------------------------------------------


def test_duplicate_scheduled_execution_reuses_completed_durable_job(
    scheduler_session_factory, monkeypatch
):
    reports = [{"filename": "repeat.pdf", "pdf_bytes": b"repeat scheduled bytes"}]
    calls = []

    def process(*args, **kwargs):
        calls.append(True)
        return _processing_result()

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    scheduler = _persistent_scheduler(
        scheduler_session_factory, reports=reports
    )

    first = scheduler.run_now()
    second = scheduler.run_now()

    assert first["results"][0]["status"] == "success"
    assert second["results"][0]["duplicate"] is True
    assert second["results"][0]["job"]["job_id"] == first["results"][0]["job"]["job_id"]
    assert (
        second["results"][0]["job"]["report_id"]
        == first["results"][0]["job"]["report_id"]
    )
    assert calls == [True]
    with scheduler_session_factory() as session:
        assert session.scalar(select(func.count(Report.id))) == 1
        assert session.scalar(select(func.count(Job.id))) == 1
        assert session.scalar(select(func.count(Result.id))) == 1


def test_concurrent_persistent_scheduled_runs_stay_serialized(
    scheduler_session_factory, monkeypatch
):
    reports = [{"filename": "concurrent.pdf", "pdf_bytes": b"concurrent scheduled"}]
    entered = threading.Event()
    release = threading.Event()

    def process(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return _processing_result()

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    scheduler = _persistent_scheduler(scheduler_session_factory, reports=reports)
    outcomes = []
    worker = threading.Thread(target=lambda: outcomes.append(scheduler.run_now()))
    worker.start()
    try:
        assert entered.wait(timeout=5)
        with pytest.raises(SchedulerExecutionInProgress):
            scheduler.run_now()
    finally:
        release.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert outcomes[0]["results"][0]["status"] == "success"
    with scheduler_session_factory() as session:
        assert session.scalar(select(func.count(Job.id))) == 1
        assert session.scalar(select(Job.status)) == "COMPLETED"


def test_failed_scheduled_job_is_retryable_then_completes(
    scheduler_session_factory, monkeypatch
):
    reports = [{"filename": "retry.pdf", "pdf_bytes": b"retry scheduled bytes"}]
    calls = []

    def process(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise batch_processor.PDFReadError("database hiccup")
        return _processing_result()

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    scheduler = _persistent_scheduler(scheduler_session_factory, reports=reports)

    first = scheduler.run_now()
    second = scheduler.run_now()

    assert first["results"][0]["status"] == "failed"
    assert first["results"][0]["job"]["database_status"] == "FAILED"
    assert second["results"][0]["status"] == "success"
    assert second["results"][0]["job"]["job_id"] == first["results"][0]["job"]["job_id"]
    assert second["results"][0]["job"]["attempts"] == 2
    assert calls == [True, True]
    with scheduler_session_factory() as session:
        job = session.scalar(select(Job))
        assert job.status == "COMPLETED"
        assert job.result.result_json["historical_changes"]["status"] == "FIRST_REPORT"


def test_persisted_failed_result_is_not_retried_by_scheduler(
    scheduler_session_factory, monkeypatch
):
    reports = [{"filename": "invalid.pdf", "pdf_bytes": b"invalid scheduled bytes"}]
    calls = []

    def process(*args, **kwargs):
        calls.append(True)
        return _processing_result(valid=False)

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    scheduler = _persistent_scheduler(scheduler_session_factory, reports=reports)

    first = scheduler.run_now()
    second = scheduler.run_now()

    assert first["results"][0]["status"] == "failed"
    assert second["results"][0]["status"] == "failed"
    assert second["results"][0]["duplicate"] is True
    assert second["results"][0]["error"]["code"] == "job_not_claimable"
    assert calls == [True]
    with scheduler_session_factory() as session:
        job = session.scalar(select(Job))
        assert job.status == "FAILED"
        assert job.attempts == 1
        assert job.result is not None
        assert job.result.result_json["is_complete"] is False


def test_stale_running_scheduled_job_is_recovered_then_retried(
    scheduler_session_factory, monkeypatch
):
    reports = [{"filename": "stale.pdf", "pdf_bytes": b"stale scheduled bytes"}]
    calls = []

    def process(*args, **kwargs):
        calls.append(True)
        return _processing_result()

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    scheduler = _persistent_scheduler(scheduler_session_factory, reports=reports)

    # Seed a stale RUNNING job for this report's idempotency key so the first
    # scheduled run cannot claim it; recovery must re-enable the retry.
    file_hash = batch_processor._input_file_hash(reports[0])
    reference_fingerprint = batch_processor._stable_fingerprint(
        [], sort_records=True
    )
    idempotency_key = batch_processor._make_idempotency_key(
        file_hash,
        reference_fingerprint,
        batch_processor._processing_config_fingerprint(
            batch_processor.DEFAULT_PROCESSING_CONFIG
        ),
        investor_ref="OPAQUE-SCHED-INVESTOR",
    )
    now = datetime.now(timezone.utc)
    with scheduler_session_factory() as session:
        report = Report(
            file_hash=file_hash,
            filename="stale.pdf",
            investor_ref="OPAQUE-SCHED-INVESTOR",
            received_at=now - timedelta(days=2),
        )
        session.add(report)
        session.flush()
        session.add(Job(
            report_id=report.id,
            status="RUNNING",
            idempotency_key=idempotency_key,
            started_at=now - timedelta(days=2),
            heartbeat_at=now - timedelta(days=2),
        ))
        session.commit()

    blocked = scheduler.run_now()
    assert blocked["results"][0]["status"] == "success"
    assert calls == [True]
    with scheduler_session_factory() as session:
        jobs = list(session.scalars(select(Job)))
        assert len(jobs) == 1
        job = jobs[0]
        assert job.status == "COMPLETED"
        assert job.recovery_count == 1
        assert job.error_code == "STALE_JOB_RECOVERED"
        assert job.result.result_json["historical_changes"]["status"] == (
            "FIRST_REPORT"
        )


def test_store_recover_stale_jobs_validates_its_window(
    scheduler_session_factory,
):
    store = DatabaseJobStore(scheduler_session_factory)
    with pytest.raises(ValueError, match="stale_after"):
        store.recover_stale_jobs(timedelta(0))


# ---------------------------------------------------------------------------
# 10: database connection failures and safe logging
# ---------------------------------------------------------------------------


def test_job_store_failure_fails_scheduled_run_closed(caplog):
    def factory():
        raise RuntimeError("database connection detail")

    scheduler = DailyCASScheduler(
        reports_provider=lambda: [],
        reference_data_provider=lambda: [],
        database_reference_provider=_provider(),
        config=SchedulerConfig(),
        job_store_factory=factory,
        scheduled_identity_resolver=lambda report: "OPAQUE-SCHED-A",
    )

    with caplog.at_level(logging.ERROR):
        with pytest.raises(RuntimeError, match="job store is unavailable"):
            scheduler.run_now()

    events = [getattr(record, "event", None) for record in caplog.records]
    assert "cas_scheduler_job_store_unavailable" in events
    assert "cas_batch_failed" in events
    assert "database connection detail" not in caplog.text


def test_stale_recovery_failure_fails_scheduled_run_closed(caplog):
    class UnusableStore:
        def recover_stale_jobs(self, stale_after):
            raise RuntimeError("recovery backend detail")

    scheduler = DailyCASScheduler(
        reports_provider=lambda: [],
        reference_data_provider=lambda: [],
        database_reference_provider=_provider(),
        config=SchedulerConfig(),
        job_store_factory=lambda: UnusableStore(),
        scheduled_identity_resolver=lambda report: "OPAQUE-SCHED-A",
    )

    with caplog.at_level(logging.ERROR):
        with pytest.raises(RuntimeError, match="job store is unavailable"):
            scheduler.run_now()

    events = [getattr(record, "event", None) for record in caplog.records]
    assert "cas_scheduler_stale_recovery_failed" in events
    assert "cas_batch_failed" in events
    assert "recovery backend detail" not in caplog.text


def test_persistent_scheduler_logging_omits_sensitive_values(
    scheduler_session_factory, monkeypatch, caplog
):
    reports = [{"filename": "private.pdf", "pdf_bytes": b"private bytes", "password": PASSWORD}]
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _processing_result(),
    )
    scheduler = _persistent_scheduler(scheduler_session_factory, reports=reports)

    with caplog.at_level(logging.INFO):
        scheduler.run_now()

    assert "cas_batch_completed" in [
        getattr(record, "event", None) for record in caplog.records
    ]
    assert PASSWORD not in caplog.text

"""Batch-to-database integration tests using an isolated SQLite database."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
import hashlib
from threading import Barrier
from uuid import UUID

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.extraction.pdf_reader import PDFReadError
from app.db.models import Holding, Job, Report, Result, Transaction
from app.db.repositories import ArbitrageFundRepository, JobRepository
from app.db.repositories.result import ResultRepository
from app.arbitrage.provider import DatabaseArbitrageReferenceProvider
from app.db.session import Base
from app.services import batch_processor
from app.services.database_job_store import DatabaseJobStore
from app.services.job_store import InMemoryJobStore


@pytest.fixture
def database_batch_session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'database-batch.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _report_values(report, file_hash):
    return {
        "filename": report["filename"],
        "file_hash": file_hash,
        # Injected test identity; production identity remains an application decision.
        "investor_ref": "OPAQUE-TEST-INVESTOR",
    }


def _processing_result(*, valid=True, malformed_second_scheme=False):
    schemes = [{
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
    }]
    if malformed_second_scheme:
        schemes.append({"scheme_name": "Missing AMC"})
    return {
        "filename": "statement.pdf",
        "cas_data": {
            "statement_period": {"start": "2026-01-01", "end": "2026-06-30"},
            "schemes": schemes,
        },
        "errors": [] if valid else ["CAS validation failed"],
        "is_valid": valid,
        "matching_result": {"matched_count": 1, "unmatched_count": 0},
        "transaction_analysis": {},
        "switch_analysis": {},
    }


def _batch(report, store, *, provider=_report_values):
    return batch_processor.process_cas_batch(
        [report],
        reference_data=[],
        job_store=store,
        report_values_provider=provider,
    )


def test_database_batch_claims_and_atomically_persists_success(
    database_batch_session_factory, monkeypatch
):
    calls = []

    def process(*args, **kwargs):
        calls.append(True)
        return _processing_result()

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    store = DatabaseJobStore(database_batch_session_factory)
    report = {"filename": "statement.pdf", "pdf_bytes": b"database batch pdf"}

    response = _batch(report, store)

    result_row = response["results"][0]
    assert result_row["status"] == "success"
    assert result_row["job"]["status"] == "COMPLETED"
    assert result_row["result"]["historical_changes"]["status"] == "INCOMPLETE"
    assert calls == [True]
    with database_batch_session_factory() as session:
        job = session.get(Job, UUID(result_row["job"]["job_id"]))
        assert job is not None
        assert job.report_id is not None
        assert job.report.investor_ref == "OPAQUE-TEST-INVESTOR"
        assert job.status == "COMPLETED"
        assert job.attempts == 1
        assert job.claim_generation == 1
        assert job.result is not None
        assert session.scalar(select(func.count(Report.id))) == 1
        assert session.scalar(select(func.count(Holding.id))) == 1
        assert session.scalar(select(func.count(Transaction.id))) == 1
        assert session.scalar(select(func.count(Result.id))) == 1


def test_database_batch_response_propagates_first_report_history(
    database_batch_session_factory, monkeypatch
):
    processing_result = _processing_result()
    processing_result["is_complete"] = True
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: processing_result,
    )

    response = _batch(
        {"filename": "first-history.pdf", "pdf_bytes": b"first history batch"},
        DatabaseJobStore(database_batch_session_factory),
    )

    historical = response["results"][0]["result"]["historical_changes"]
    assert historical["status"] == "FIRST_REPORT"
    assert historical["previous_report_id"] is None
    assert historical["changes"] == []


def test_database_batch_response_propagates_compared_history(
    database_batch_session_factory, monkeypatch
):
    investor_ref = "OPAQUE-TEST-INVESTOR"
    with database_batch_session_factory() as session:
        previous_report = Report(
            file_hash="d" * 64,
            filename="previous-batch.pdf",
            investor_ref=investor_ref,
            received_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        session.add(previous_report)
        session.flush()
        previous_job = Job(
            report_id=previous_report.id,
            status="COMPLETED",
            finished_at=datetime.now(timezone.utc) - timedelta(days=1),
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
        previous_report_id = str(previous_report.id)
        session.commit()

    processing_result = _processing_result()
    processing_result["is_complete"] = True
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: processing_result,
    )
    response = _batch(
        {"filename": "compared-history.pdf", "pdf_bytes": b"compared history batch"},
        DatabaseJobStore(database_batch_session_factory),
    )

    historical = response["results"][0]["result"]["historical_changes"]
    assert historical["status"] == "COMPARED"
    assert historical["previous_report_id"] == previous_report_id
    assert {change["change_type"] for change in historical["changes"]} >= {
        "UNITS_INCREASED",
        "NAV_INCREASED",
        "VALUATION_INCREASED",
    }


def test_database_batch_reuses_completed_duplicate_without_processing_again(
    database_batch_session_factory, monkeypatch
):
    calls = []

    def process(*args, **kwargs):
        calls.append(True)
        return _processing_result()

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    store = DatabaseJobStore(database_batch_session_factory)
    report = {"filename": "repeat.pdf", "pdf_bytes": b"same request bytes"}

    first = _batch(report, store)["results"][0]
    second = _batch(report, store)["results"][0]

    assert first["status"] == "success"
    assert second["duplicate"] is True
    assert second["job"]["status"] == "COMPLETED"
    assert second["job"]["job_id"] == first["job"]["job_id"]
    assert calls == [True]
    with database_batch_session_factory() as session:
        assert session.scalar(select(func.count(Report.id))) == 1
        assert session.scalar(select(func.count(Job.id))) == 1


def test_database_batch_scopes_identical_pdf_jobs_to_investor(
    database_batch_session_factory, monkeypatch
):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _processing_result(),
    )
    store = DatabaseJobStore(database_batch_session_factory)
    report = {"filename": "shared.pdf", "pdf_bytes": b"same investor-scoped bytes"}

    def submit(investor_ref):
        return _batch(
            report,
            store,
            provider=lambda current, file_hash: {
                "filename": current["filename"],
                "file_hash": file_hash,
                "investor_ref": investor_ref,
            },
        )["results"][0]

    first = submit("OPAQUE-INVESTOR-A")
    repeated = submit("OPAQUE-INVESTOR-A")
    other_investor = submit("OPAQUE-INVESTOR-B")

    assert repeated["duplicate"] is True
    assert repeated["job"]["job_id"] == first["job"]["job_id"]
    assert other_investor["job"]["job_id"] != first["job"]["job_id"]
    with database_batch_session_factory() as session:
        assert session.scalar(select(func.count(Report.id))) == 2
        assert session.scalar(select(func.count(Job.id))) == 2
        assert set(session.scalars(select(Report.investor_ref))) == {
            "OPAQUE-INVESTOR-A",
            "OPAQUE-INVESTOR-B",
        }
        first_job = session.get(Job, UUID(first["job"]["job_id"]))
        other_job = session.get(Job, UUID(other_investor["job"]["job_id"]))
        assert first_job.report_id != other_job.report_id
        assert first_job.report.investor_ref == "OPAQUE-INVESTOR-A"
        assert other_job.report.investor_ref == "OPAQUE-INVESTOR-B"


def test_concurrent_database_submissions_for_different_investors_are_separate(
    database_batch_session_factory, monkeypatch
):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _processing_result(),
    )
    store = DatabaseJobStore(database_batch_session_factory)
    report = {"filename": "concurrent-shared.pdf", "pdf_bytes": b"same concurrent PDF"}
    metadata_ready = Barrier(2)

    def submit(investor_ref):
        def report_values(current, file_hash):
            metadata_ready.wait(timeout=5)
            return {
                "filename": current["filename"],
                "file_hash": file_hash,
                "investor_ref": investor_ref,
            }

        response = batch_processor.process_cas_batch(
            [report],
            reference_data=[],
            job_store=store,
            report_values_provider=report_values,
        )
        return response["results"][0]

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(submit, ("OPAQUE-CONCURRENT-A", "OPAQUE-CONCURRENT-B")))

    assert all(result["status"] == "success" for result in results)
    job_ids = {result["job"]["job_id"] for result in results}
    assert len(job_ids) == 2
    with database_batch_session_factory() as session:
        assert session.scalar(select(func.count(Report.id))) == 2
        assert session.scalar(select(func.count(Job.id))) == 2
        jobs = [session.get(Job, UUID(job_id)) for job_id in job_ids]
        assert len({job.report_id for job in jobs}) == 2
        assert {job.report.investor_ref for job in jobs} == {
            "OPAQUE-CONCURRENT-A",
            "OPAQUE-CONCURRENT-B",
        }


def test_database_batch_reports_running_duplicate_without_second_execution(
    database_batch_session_factory, monkeypatch
):
    import threading

    entered = threading.Event()
    release = threading.Event()
    calls = []

    def process(*args, **kwargs):
        calls.append(True)
        entered.set()
        assert release.wait(timeout=5)
        return _processing_result()

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    store = DatabaseJobStore(database_batch_session_factory)
    report = {"filename": "running.pdf", "pdf_bytes": b"running request bytes"}
    first_result = []
    worker = threading.Thread(target=lambda: first_result.append(_batch(report, store)))
    worker.start()
    try:
        assert entered.wait(timeout=5)
        duplicate = _batch(report, store)["results"][0]
    finally:
        release.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert first_result[0]["results"][0]["status"] == "success"
    assert duplicate["status"] == "in_progress"
    assert duplicate["job"]["status"] == "RUNNING"
    assert calls == [True]


def test_database_batch_not_claimable_result_is_not_processed_again(
    database_batch_session_factory, monkeypatch
):
    calls = []

    def process(*args, **kwargs):
        calls.append(True)
        return _processing_result(valid=False)

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    store = DatabaseJobStore(database_batch_session_factory)
    report = {"filename": "invalid.pdf", "pdf_bytes": b"invalid cas bytes"}

    first = _batch(report, store)["results"][0]
    second = _batch(report, store)["results"][0]

    assert first["status"] == "failed"
    assert second["status"] == "failed"
    assert second["error"]["code"] == "job_not_claimable"
    assert second["job"]["status"] == "FAILED"
    assert calls == [True]
    with database_batch_session_factory() as session:
        job = session.get(Job, UUID(second["job"]["job_id"]))
        assert job.status == "FAILED"
        assert job.attempts == 1
        assert job.result is not None


def test_database_batch_preserves_existing_partial_status_when_not_claimable(
    database_batch_session_factory, monkeypatch
):
    report_input = {"filename": "partial.pdf", "pdf_bytes": b"partial job bytes"}
    file_hash = batch_processor._input_file_hash(report_input)
    idempotency_key = batch_processor._make_idempotency_key(
        file_hash,
        batch_processor._stable_fingerprint([], sort_records=True),
        batch_processor._processing_config_fingerprint(
            batch_processor.DEFAULT_PROCESSING_CONFIG
        ),
        investor_ref="OPAQUE-TEST-INVESTOR",
    )
    with database_batch_session_factory() as session:
        report = Report(
            filename=report_input["filename"],
            file_hash=file_hash,
            investor_ref="OPAQUE-TEST-INVESTOR",
        )
        session.add(report)
        session.flush()
        session.add(Job(
            report_id=report.id,
            status="PARTIAL",
            idempotency_key=idempotency_key,
        ))
        session.commit()

    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: pytest.fail("A partial job must not be processed"),
    )
    response = batch_processor.process_cas_batch(
        [report_input], reference_data=[],
        job_store=DatabaseJobStore(database_batch_session_factory),
        report_values_provider=_report_values,
    )["results"][0]

    assert response["status"] == "failed"
    assert response["error"]["code"] == "job_not_claimable"
    assert response["job"]["database_status"] == "PARTIAL"


def test_database_batch_failure_without_result_is_retryable(
    database_batch_session_factory, monkeypatch
):
    calls = []

    def process(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise PDFReadError("safe test failure")
        return _processing_result()

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    store = DatabaseJobStore(database_batch_session_factory)
    report = {"filename": "retry.pdf", "pdf_bytes": b"retryable request bytes"}

    first = _batch(report, store)["results"][0]
    with database_batch_session_factory() as session:
        job = session.get(Job, UUID(first["job"]["job_id"]))
        assert job.error_code == "PROCESSING_FAILED"
        assert job.result is None
    second = _batch(report, store)["results"][0]

    assert first["status"] == "failed"
    assert second["status"] == "success"
    assert second["job"]["job_id"] == first["job"]["job_id"]
    assert second["job"]["attempts"] == 2
    assert calls == [True, True]
    with database_batch_session_factory() as session:
        job = session.get(Job, UUID(second["job"]["job_id"]))
        assert job.status == "COMPLETED"
        assert job.claim_generation == 2
        assert job.result is not None


def test_database_batch_persistence_failure_rolls_back_partial_records(
    database_batch_session_factory, monkeypatch
):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _processing_result(malformed_second_scheme=True),
    )
    store = DatabaseJobStore(database_batch_session_factory)
    report = {"filename": "rollback.pdf", "pdf_bytes": b"rollback request bytes"}

    response = _batch(report, store)["results"][0]

    assert response["status"] == "failed"
    assert response["error"]["code"] == "invalid_report"
    with database_batch_session_factory() as session:
        job = session.get(Job, UUID(response["job"]["job_id"]))
        assert job.status == "FAILED"
        assert job.result is None
        assert session.scalar(select(func.count(Report.id))) == 1
        assert session.scalar(select(func.count(Holding.id))) == 0
        assert session.scalar(select(func.count(Transaction.id))) == 0
        assert session.scalar(select(func.count(Result.id))) == 0


def test_database_batch_marks_failed_after_late_result_insert_failure(
    database_batch_session_factory, monkeypatch
):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _processing_result(),
    )
    original_create = ResultRepository.create
    insert_attempts = []

    def fail_first_result_insert(repository, *args, **kwargs):
        insert_attempts.append(True)
        if len(insert_attempts) == 1:
            raise RuntimeError("controlled late result insert failure")
        return original_create(repository, *args, **kwargs)

    monkeypatch.setattr(ResultRepository, "create", fail_first_result_insert)
    store = DatabaseJobStore(database_batch_session_factory)
    report = {"filename": "result-failure.pdf", "pdf_bytes": b"result insert failure"}

    response = _batch(report, store)["results"][0]

    assert response["status"] == "failed"
    assert response["error"]["code"] == "processing_error"
    assert response["result"] is None
    assert len(insert_attempts) == 1
    with database_batch_session_factory() as session:
        job = session.get(Job, UUID(response["job"]["job_id"]))
        assert job.status == "FAILED"
        assert job.result is None
        assert session.scalar(select(func.count(Holding.id))) == 0
        assert session.scalar(select(func.count(Transaction.id))) == 0
        assert session.scalar(select(func.count(Result.id))) == 0


def test_database_batch_rejects_stale_claim_generation_before_persistence(
    database_batch_session_factory, monkeypatch
):
    def recover_and_reclaim(*args, **kwargs):
        with database_batch_session_factory() as session:
            job = session.scalar(select(Job))
            recovered = JobRepository(session).recover_stale_running(
                timedelta(seconds=1),
                now=datetime.now(timezone.utc) + timedelta(hours=1),
            )
            assert recovered == 1
            session.commit()
            job_id = job.id

        with database_batch_session_factory() as session:
            replacement = JobRepository(session).claim(job_id)
            assert replacement.claimed
            session.commit()
            assert replacement.job.claim_generation == 2

        return _processing_result()

    monkeypatch.setattr(batch_processor, "process_cas_pdf", recover_and_reclaim)
    store = DatabaseJobStore(database_batch_session_factory)
    report = {"filename": "fenced.pdf", "pdf_bytes": b"fenced request bytes"}

    response = _batch(report, store)["results"][0]

    assert response["status"] == "failed"
    assert response["result"] is None
    with database_batch_session_factory() as session:
        job = session.scalar(select(Job))
        assert job.id == UUID(response["job"]["job_id"])
        assert job.status == "RUNNING"
        assert job.claim_generation == 2
        assert job.result is None
        assert session.scalar(select(func.count(Holding.id))) == 0
        assert session.scalar(select(func.count(Transaction.id))) == 0
        assert session.scalar(select(func.count(Result.id))) == 0


def test_database_batch_requires_injected_report_metadata_for_new_job(
    database_batch_session_factory, monkeypatch
):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _processing_result(),
    )
    store = DatabaseJobStore(database_batch_session_factory)
    report = {"filename": "no-identity.pdf", "pdf_bytes": b"missing identity"}

    response = batch_processor.process_cas_batch(
        [report], reference_data=[], job_store=store
    )["results"][0]

    assert response["status"] == "failed"
    assert response["error"]["code"] == "job_store_error"
    with database_batch_session_factory() as session:
        assert session.scalar(select(func.count(Report.id))) == 0
        assert session.scalar(select(func.count(Job.id))) == 0


def test_report_values_provider_must_preserve_computed_file_hash(
    database_batch_session_factory,
):
    store = DatabaseJobStore(database_batch_session_factory)
    report = {"filename": "wrong-hash.pdf", "pdf_bytes": b"actual file bytes"}

    response = batch_processor.process_cas_batch(
        [report],
        reference_data=[],
        job_store=store,
        report_values_provider=lambda current, file_hash: {
            "filename": current["filename"],
            "file_hash": "0" * 64,
            "investor_ref": "OPAQUE-TEST-INVESTOR",
        },
    )["results"][0]

    assert response["error"]["code"] == "job_store_error"
    with database_batch_session_factory() as session:
        assert session.scalar(select(func.count(Report.id))) == 0
        assert session.scalar(select(func.count(Job.id))) == 0


def test_database_reference_provider_supplies_matcher_data_and_as_of_lookup(
    database_batch_session_factory, monkeypatch
):
    with database_batch_session_factory() as session:
        repository = ArbitrageFundRepository(session)
        for nav, nav_date in (
            ("10.25", date(2026, 1, 31)),
            ("11.00", date(2026, 7, 31)),
        ):
            repository.create(
                amc="Example AMC",
                scheme_name="Example Fund",
                isin="INF000000001",
                nav=Decimal(nav),
                nav_date=nav_date,
                source="provider-a",
            )
        session.commit()

    provider = DatabaseArbitrageReferenceProvider(
        database_batch_session_factory, source="provider-a"
    )
    captured = {}

    def process(pdf_path, filename, **kwargs):
        captured.update(kwargs)
        cas_data = _processing_result()["cas_data"]
        from app.services.fund_matcher import match_funds

        matching = match_funds(cas_data, reference_index=kwargs["reference_index"])
        captured["matched_reference"] = matching["matched"][0]["reference_fund"]
        captured["as_of_observation"] = kwargs["reference_nav_lookup"](
            "INF000000001", date(2026, 6, 30), kwargs["reference_source"]
        )
        return _processing_result()

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    response = batch_processor.process_cas_batch(
        [{"filename": "provider.pdf", "pdf_bytes": b"provider batch input"}],
        database_reference_provider=provider,
        job_store=InMemoryJobStore(),
    )

    assert response["results"][0]["status"] == "success"
    assert captured["matched_reference"]["nav"] == Decimal("11.00")
    assert captured["matched_reference"]["source"] == "provider-a"
    assert captured["as_of_observation"]["nav"] == Decimal("10.25")
    assert captured["as_of_observation"]["nav_date"] == "2026-01-31"
    assert captured["as_of_observation"]["source"] == "provider-a"
    assert captured["reference_source"] == "provider-a"


def test_database_reference_provider_error_never_falls_back_to_csv(monkeypatch):
    class UnavailableProvider:
        source = "provider-a"

        def get_reference_data(self):
            raise RuntimeError("database reference unavailable")

        def get_nav_on_or_before(self, isin, statement_date, source=None):
            raise AssertionError("NAV lookup must not run after provider failure")

    def csv_fallback_must_not_run():
        pytest.fail("database provider failure fell back to sample CSV")

    def processor_must_not_run(*args, **kwargs):
        pytest.fail("PDF processing ran without required reference data")

    monkeypatch.setattr(
        batch_processor, "load_default_reference_data", csv_fallback_must_not_run
    )
    monkeypatch.setattr(batch_processor, "process_cas_pdf", processor_must_not_run)

    response = batch_processor.process_cas_batch(
        [{"filename": "unavailable.pdf", "pdf_bytes": b"reference unavailable"}],
        database_reference_provider=UnavailableProvider(),
        job_store=InMemoryJobStore(),
    )

    assert response["results"][0]["status"] == "failed"
    assert response["results"][0]["error"]["code"] == "reference_data_error"


def test_batch_without_database_provider_keeps_existing_processor_arguments(
    monkeypatch,
):
    captured = {}

    def process(pdf_path, filename, **kwargs):
        captured.update(kwargs)
        return _processing_result()

    monkeypatch.setattr(batch_processor, "process_cas_pdf", process)
    response = batch_processor.process_cas_batch(
        [{"filename": "csv-compatible.pdf", "pdf_bytes": b"existing workflow"}],
        reference_data=[],
        job_store=InMemoryJobStore(),
    )

    assert response["results"][0]["status"] == "success"
    assert "reference_nav_lookup" not in captured
    assert "reference_source" not in captured

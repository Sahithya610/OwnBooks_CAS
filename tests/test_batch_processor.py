import json
import os
import threading

import pytest

from app.services import batch_processor
from app.extraction.pdf_reader import PDFReadError
from app.services.job_store import (
    DATABASE_JOB_STATUS,
    InMemoryJobStore,
    JobStatus,
)
from scripts.make_synthetic_cas import PASSWORD, generate_dataset


def _generated_by_name(tmp_path):
    return {
        pdf.stem: (pdf, expected)
        for pdf, expected in generate_dataset(tmp_path)
    }


def test_batch_continues_after_bad_pdf_and_preserves_input_order(tmp_path):
    generated = _generated_by_name(tmp_path)
    valid_pdf, expected_path = generated["cas_demo"]
    invalid_cas_pdf = generated["cas_invalid_values"][0]
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    bad_pdf = tmp_path / "corrupted.pdf"
    bad_pdf.write_bytes(b"not a pdf")
    references = [
        {"isin": scheme["isin"], "nav": scheme["nav"]}
        for scheme in expected["schemes"]
    ]

    result = batch_processor.process_cas_batch(
        [
            {"filename": "first.pdf", "pdf_bytes": valid_pdf.read_bytes()},
            {"filename": "second.pdf", "pdf_path": invalid_cas_pdf},
            {"filename": "third.pdf", "pdf_path": bad_pdf},
        ],
        reference_data=references,
    )

    assert [row["filename"] for row in result["results"]] == [
        "first.pdf", "second.pdf", "third.pdf",
    ]
    assert [row["index"] for row in result["results"]] == [0, 1, 2]
    assert [row["status"] for row in result["results"]] == [
        "success", "failed", "failed",
    ]
    assert result["results"][1]["error"]["code"] == "invalid_cas"
    assert result["results"][1]["result"]["errors"]
    assert result["results"][2]["error"]["code"] == "pdf_error"
    assert result["summary"]["total_reports"] == 3
    assert result["summary"]["successful_reports"] == 1
    assert result["summary"]["failed_reports"] == 2
    assert result["summary"]["total_holdings_processed"] == 2 * expected["scheme_count"]
    assert result["summary"]["execution_duration_seconds"] >= 0
    json.dumps(result, allow_nan=False)


def test_empty_batch_returns_zero_summary_without_loading_reference_data(monkeypatch):
    def should_not_load(*args, **kwargs):
        pytest.fail("Empty batch should not load reference data")

    monkeypatch.setattr(batch_processor, "load_default_reference_data", should_not_load)

    result = batch_processor.process_cas_batch([], reference_data=[None])

    assert result["results"] == []
    assert result["summary"]["total_reports"] == 0
    assert result["summary"]["successful_reports"] == 0
    assert result["summary"]["failed_reports"] == 0
    assert result["summary"]["total_holdings_processed"] == 0
    json.dumps(result, allow_nan=False)


def test_invalid_reference_data_fails_each_report_without_processing(tmp_path, monkeypatch):
    generated = _generated_by_name(tmp_path)
    valid_pdf = generated["cas_demo"][0]

    def should_not_process(*args, **kwargs):
        pytest.fail("Report processing continued with invalid reference data")

    monkeypatch.setattr(batch_processor, "process_cas_pdf", should_not_process)
    result = batch_processor.process_cas_batch(
        [
            {"filename": "one.pdf", "pdf_path": valid_pdf},
            {"filename": "two.pdf", "pdf_bytes": valid_pdf.read_bytes()},
        ],
        reference_data=[{"isin": "bad", "nav": float("nan")}],
    )

    assert [row["status"] for row in result["results"]] == ["failed", "failed"]
    assert all(
        row["error"]["code"] == "reference_data_error"
        for row in result["results"]
    )
    assert result["summary"]["successful_reports"] == 0
    assert result["summary"]["failed_reports"] == 2


def test_reference_data_is_indexed_once_and_shared_for_large_holding_batch(monkeypatch):
    original_builder = batch_processor.build_reference_match_index
    calls = []

    def counting_builder(records):
        index = original_builder(records)
        calls.append(index)
        return index

    holdings = [{"id": number} for number in range(1001)]
    received_indexes = []

    def fake_processor(pdf_path, filename, password=None, reference_index=None):
        received_indexes.append(reference_index)
        return {
            "filename": filename,
            "cas_data": {"schemes": holdings},
            "errors": [],
            "is_valid": True,
            "matching_result": {"matched": [], "unmatched": []},
            "transaction_analysis": {},
            "switch_analysis": {},
        }

    monkeypatch.setattr(batch_processor, "build_reference_match_index", counting_builder)
    monkeypatch.setattr(batch_processor, "process_cas_pdf", fake_processor)

    result = batch_processor.process_cas_batch(
        [
            {"filename": "large-1.pdf", "pdf_path": "unused-1.pdf"},
            {"filename": "large-2.pdf", "pdf_path": "unused-2.pdf"},
        ],
        reference_data=[],
    )

    assert len(calls) == 1
    assert received_indexes == [calls[0], calls[0]]
    assert result["summary"]["total_holdings_processed"] == 2002
    assert result["summary"]["successful_reports"] == 2
    json.dumps(result, allow_nan=False)


def test_batch_removes_temporary_pdf_when_processing_fails(monkeypatch):
    temp_paths = []

    def fail_after_receiving_path(pdf_path, filename, password=None, reference_index=None):
        temp_paths.append(pdf_path)
        raise RuntimeError("internal processing details")

    monkeypatch.setattr(batch_processor, "process_cas_pdf", fail_after_receiving_path)
    result = batch_processor.process_cas_batch(
        [{"filename": "temporary.pdf", "pdf_bytes": b"pdf bytes"}],
        reference_data=[],
    )

    assert result["results"][0]["status"] == "failed"
    assert result["results"][0]["error"]["message"] == "CAS report processing failed"
    assert len(temp_paths) == 1
    assert not os.path.exists(temp_paths[0])


def test_batch_passes_passwords_per_report_without_returning_them(tmp_path):
    protected_pdf, _ = _generated_by_name(tmp_path)["cas_password_protected"]
    pdf_bytes = protected_pdf.read_bytes()

    result = batch_processor.process_cas_batch(
        [
            {
                "filename": "correct.pdf",
                "pdf_bytes": pdf_bytes,
                "password": PASSWORD,
            },
            {"filename": "missing-password.pdf", "pdf_bytes": pdf_bytes},
            {
                "filename": "incorrect-password.pdf",
                "pdf_bytes": pdf_bytes,
                "password": "incorrect",
            },
        ],
        reference_data=[],
    )

    assert [row["status"] for row in result["results"]] == [
        "success", "failed", "failed",
    ]
    assert result["results"][1]["error"]["code"] == "pdf_error"
    assert PASSWORD not in json.dumps(result)


def _successful_pipeline_result(filename):
    return {
        "filename": filename,
        "cas_data": {
            "schemes": [{
                "transactions": [{"type": "Purchase"}],
            }]
        },
        "errors": [],
        "is_valid": True,
        "matching_result": {"matched_count": 1, "unmatched_count": 0},
        "transaction_analysis": {},
        "switch_analysis": {},
    }


def test_successful_duplicate_uses_cached_result_and_job_metadata(monkeypatch):
    calls = []

    def fake_processor(pdf_path, filename, **kwargs):
        calls.append(filename)
        return _successful_pipeline_result(filename)

    monkeypatch.setattr(batch_processor, "process_cas_pdf", fake_processor)
    store = InMemoryJobStore()
    report = {"filename": "same.pdf", "pdf_bytes": b"same pdf bytes"}
    references = [{"isin": "TEST-1", "nav": 10}]

    first = batch_processor.process_cas_batch([report], references, job_store=store)
    second = batch_processor.process_cas_batch([report], references, job_store=store)

    assert calls == ["same.pdf"]
    first_row, second_row = first["results"][0], second["results"][0]
    assert first_row["job"]["status"] == "COMPLETED"
    assert first_row["job"]["database_status"] == "COMPLETED"
    assert "historical_changes" not in first_row["result"]
    assert first_row["job"]["started_at"]
    assert first_row["job"]["completed_at"]
    assert first_row["job"]["duration_seconds"] >= 0
    assert first_row["job"]["processing_counts"] == {
        "holdings_processed": 1,
        "transactions_processed": 1,
        "matched_holdings": 1,
        "unmatched_holdings": 0,
    }
    assert second_row["duplicate"] is True
    assert second_row["job"]["job_id"] == first_row["job"]["job_id"]
    assert second["summary"]["duplicate_reports"] == 1
    assert second["summary"]["total_holdings_processed"] == 0
    json.dumps(second, allow_nan=False)


def test_job_store_exposes_pending_and_database_status_mapping():
    store = InMemoryJobStore()
    job, disposition = store.claim("pending-key")
    assert disposition == "claimed"
    assert job["status"] == JobStatus.PENDING.value
    assert DATABASE_JOB_STATUS[job["status"]] == "QUEUED"

    running = store.mark_running(job["job_id"])
    assert running["status"] == JobStatus.RUNNING.value
    failed = store.fail(job["job_id"], {}, 0.01)
    assert failed["status"] == JobStatus.FAILED.value
    assert store.claim("pending-key")[1] == "claimed"


def test_failed_jobs_retry_using_same_job_id(monkeypatch):
    calls = []

    def fail_once(pdf_path, filename, **kwargs):
        calls.append(filename)
        if len(calls) == 1:
            raise PDFReadError("The PDF is corrupted or cannot be read")
        return _successful_pipeline_result(filename)

    monkeypatch.setattr(batch_processor, "process_cas_pdf", fail_once)
    store = InMemoryJobStore()
    report = {"filename": "retry.pdf", "pdf_bytes": b"retry this file"}
    references = []

    first = batch_processor.process_cas_batch([report], references, job_store=store)
    second = batch_processor.process_cas_batch([report], references, job_store=store)

    assert first["results"][0]["job"]["status"] == "FAILED"
    assert first["results"][0]["job"]["database_status"] == "FAILED"
    assert second["results"][0]["job"]["status"] == "COMPLETED"
    assert second["results"][0]["job"]["job_id"] == first["results"][0]["job"]["job_id"]
    assert second["results"][0]["job"]["attempts"] == 2
    assert calls == ["retry.pdf", "retry.pdf"]


def test_reference_fingerprint_and_processing_config_create_distinct_jobs(monkeypatch):
    calls = []

    def fake_processor(pdf_path, filename, **kwargs):
        calls.append(filename)
        return _successful_pipeline_result(filename)

    monkeypatch.setattr(batch_processor, "process_cas_pdf", fake_processor)
    store = InMemoryJobStore()
    report = {"filename": "changed.pdf", "pdf_bytes": b"same input"}

    original = batch_processor.process_cas_batch(
        [report], [{"isin": "TEST-1", "nav": 10}], job_store=store,
        processing_config={"analyzer": "v1"},
    )
    changed_reference = batch_processor.process_cas_batch(
        [report], [{"isin": "TEST-1", "nav": 11}], job_store=store,
        processing_config={"analyzer": "v1"},
    )
    changed_config = batch_processor.process_cas_batch(
        [report], [{"isin": "TEST-1", "nav": 11}], job_store=store,
        processing_config={"analyzer": "v2"},
    )

    job_ids = [
        original["results"][0]["job"]["job_id"],
        changed_reference["results"][0]["job"]["job_id"],
        changed_config["results"][0]["job"]["job_id"],
    ]
    assert len(set(job_ids)) == 3
    assert calls == ["changed.pdf"] * 3


def test_concurrent_duplicate_is_reported_in_progress_without_second_execution(monkeypatch):
    entered_processor = threading.Event()
    continue_processor = threading.Event()
    calls = []

    def blocking_processor(pdf_path, filename, **kwargs):
        calls.append(filename)
        entered_processor.set()
        assert continue_processor.wait(timeout=3)
        return _successful_pipeline_result(filename)

    monkeypatch.setattr(batch_processor, "process_cas_pdf", blocking_processor)
    store = InMemoryJobStore()
    report = {"filename": "concurrent.pdf", "pdf_bytes": b"same concurrent bytes"}
    references = [{"isin": "TEST-1", "nav": 10}]
    first_result = []
    thread = threading.Thread(
        target=lambda: first_result.append(
            batch_processor.process_cas_batch([report], references, job_store=store)
        )
    )
    thread.start()
    assert entered_processor.wait(timeout=3)

    concurrent_result = batch_processor.process_cas_batch(
        [report], references, job_store=store
    )

    assert concurrent_result["results"][0]["status"] == "in_progress"
    assert concurrent_result["results"][0]["job"]["status"] == "RUNNING"
    assert concurrent_result["summary"]["in_progress_reports"] == 1
    assert concurrent_result["results"][0]["job"]["database_status"] == DATABASE_JOB_STATUS["RUNNING"]
    assert calls == ["concurrent.pdf"]
    continue_processor.set()
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert first_result[0]["results"][0]["status"] == "success"

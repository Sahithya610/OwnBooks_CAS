"""Phase 7.4: default in-memory job-store usage is guarded and observable."""

import logging

import pytest

from app.services import batch_processor
from app.services.job_store import InMemoryJobStore


class _AvailableDatabaseProvider:
    source = "provider-a"

    def get_reference_data(self):
        return [{"isin": "INF000EXAMPLE1", "nav": 10.0}]

    def get_nav_on_or_before(self, isin, statement_date, source=None):
        return {"isin": isin, "nav": 10.0, "nav_date": statement_date}


def _successful_result(filename):
    return {
        "filename": filename,
        "cas_data": {"schemes": []},
        "errors": [],
        "is_valid": True,
        "is_complete": None,
        "matching_result": {"matched": [], "unmatched": []},
        "transaction_analysis": None,
        "switch_analysis": None,
    }


def test_persistent_report_metadata_requires_explicit_job_store(monkeypatch):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: pytest.fail("processing must not start"),
    )

    with pytest.raises(ValueError, match="job_store"):
        batch_processor.process_cas_batch(
            [{"filename": "durable.pdf", "pdf_bytes": b"persistent bytes"}],
            reference_data=[],
            report_values_provider=lambda report, file_hash: {
                "filename": report["filename"],
                "file_hash": file_hash,
                "investor_ref": "OPAQUE-INVESTOR",
            },
        )


def test_default_store_usage_is_logged_and_provider_without_store_is_allowed(
    monkeypatch, caplog
):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _successful_result("provider.pdf"),
    )

    with caplog.at_level(logging.INFO):
        response = batch_processor.process_cas_batch(
            [{"filename": "provider.pdf", "pdf_bytes": b"provider bytes"}],
            database_reference_provider=_AvailableDatabaseProvider(),
        )

    assert response["results"][0]["status"] == "success"
    events = [getattr(record, "event", None) for record in caplog.records]
    assert "cas_batch_in_memory_job_store" in events


def test_plain_library_call_without_store_keeps_in_memory_behaviour(caplog, monkeypatch):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _successful_result("library.pdf"),
    )

    with caplog.at_level(logging.INFO):
        response = batch_processor.process_cas_batch(
            [{"filename": "library.pdf", "pdf_bytes": b"library bytes"}],
            reference_data=[],
        )

    assert response["results"][0]["status"] == "success"
    assert "cas_batch_in_memory_job_store" in [
        getattr(record, "event", None) for record in caplog.records
    ]


def test_explicit_job_store_suppresses_default_store_event(monkeypatch, caplog):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _successful_result("explicit.pdf"),
    )

    with caplog.at_level(logging.INFO):
        response = batch_processor.process_cas_batch(
            [{"filename": "explicit.pdf", "pdf_bytes": b"explicit bytes"}],
            reference_data=[],
            job_store=InMemoryJobStore(),
        )

    assert response["results"][0]["status"] == "success"
    events = [getattr(record, "event", None) for record in caplog.records]
    assert "cas_batch_in_memory_job_store" not in events

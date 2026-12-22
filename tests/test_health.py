import io
import json
import logging

from fastapi.testclient import TestClient

import app.main as api
from app.logging_config import SafeStructuredFormatter, configure_logging
from app.scheduler import SchedulerConfig


def test_health_is_liveness_only():
    with TestClient(api.app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "alive"}


def test_ready_reports_available_reference_data_and_disabled_scheduler(
    monkeypatch,
):
    monkeypatch.setenv("CAS_SCHEDULER_ENABLED", "false")
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", None)
    monkeypatch.setattr(api, "load_default_reference_data", lambda: [{"isin": "X", "nav": 1}])
    monkeypatch.setattr(api, "build_reference_match_index", lambda records: {})

    with TestClient(api.app) as client:
        response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"reference_data": "available", "scheduler": "disabled"},
    }


def test_ready_returns_503_when_required_reference_data_is_unavailable(
    monkeypatch,
):
    monkeypatch.setenv("CAS_SCHEDULER_ENABLED", "false")
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", None)

    def reference_data_unavailable():
        raise RuntimeError("private path and credentials must not leak")

    monkeypatch.setattr(api, "load_default_reference_data", reference_data_unavailable)

    with TestClient(api.app) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "detail": {
            "status": "not_ready",
            "checks": {"reference_data": "unavailable", "scheduler": "disabled"},
        }
    }
    assert "private path" not in response.text
    assert "credentials" not in response.text


def test_ready_fails_if_configured_scheduler_is_not_running(monkeypatch):
    monkeypatch.setattr(api.settings, "ARBITRAGE_REFERENCE_SOURCE", None)
    class StoppedScheduler:
        config = SchedulerConfig(enabled=True, daily_time="04:00", timezone="UTC")
        running = False

    monkeypatch.setattr(api.app.state, "cas_scheduler", StoppedScheduler())
    monkeypatch.setattr(api, "load_default_reference_data", lambda: [{"isin": "X", "nav": 1}])
    monkeypatch.setattr(api, "build_reference_match_index", lambda records: {})

    with TestClient(api.app) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["detail"]["checks"]["scheduler"] == "not_running"


def test_structured_formatter_omits_sensitive_messages_and_fields():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(SafeStructuredFormatter())
    logger = logging.getLogger("health.sensitive_test")
    original_level = logger.level
    original_propagate = logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        logger.info(
            "PAN ABCDE1234F investor Avery Example password secret holdings 5000",
            extra={
                "event": "cas_job_completed",
                "job_id": "job-safe-id",
                "pan": "ABCDE1234F",
                "investor_name": "Avery Example",
                "password": "secret",
                "financial_holdings": 5000,
                "holdings_processed": 2,
            },
        )
    finally:
        logger.removeHandler(handler)
        logger.setLevel(original_level)
        logger.propagate = original_propagate

    output = stream.getvalue()
    payload = json.loads(output)
    assert payload["event"] == "cas_job_completed"
    assert payload["job_id"] == "job-safe-id"
    assert payload["holdings_processed"] == 2
    for sensitive_value in ("ABCDE1234F", "Avery Example", "secret", "5000"):
        assert sensitive_value not in output


def test_configure_logging_does_not_add_duplicate_structured_handlers(monkeypatch):
    root_logger = logging.getLogger()
    original_level = root_logger.level
    original_handlers = list(root_logger.handlers)
    original_formatters = {
        handler: handler.formatter for handler in original_handlers
    }
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    try:
        first = configure_logging()
        second = configure_logging()
        own_handlers = [
            handler for handler in root_logger.handlers
            if getattr(handler, "_ownbooks_structured_handler", False)
        ]
        assert first is second
        assert len(own_handlers) == 1
        assert root_logger.level == logging.DEBUG
    finally:
        # configure_logging() intentionally mutates process-wide logger state.
        # Restore it so later caplog-based tests see the same handlers and
        # formatters they had before this test.
        for handler in list(root_logger.handlers):
            if handler not in original_handlers:
                root_logger.removeHandler(handler)
        for handler in original_handlers:
            if handler not in root_logger.handlers:
                root_logger.addHandler(handler)
            handler.setFormatter(original_formatters[handler])
        root_logger.setLevel(original_level)


def test_batch_processing_logs_safe_counts_without_cas_values(monkeypatch, caplog):
    from app.services import batch_processor
    from app.services.job_store import InMemoryJobStore

    def fake_processor(pdf_path, filename, **kwargs):
        return {
            "filename": filename,
            "cas_data": {
                "investor_name": "Avery Example",
                "pan": "ABCDE1234F",
                "schemes": [{"valuation": 123456.78, "transactions": []}],
            },
            "errors": [],
            "is_valid": True,
            "matching_result": {"matched_count": 1, "unmatched_count": 0},
            "transaction_analysis": {},
            "switch_analysis": {},
        }

    monkeypatch.setattr(batch_processor, "process_cas_pdf", fake_processor)
    with caplog.at_level(logging.INFO):
        batch_processor.process_cas_batch(
            [{"filename": "private.pdf", "pdf_bytes": b"data", "password": "secret"}],
            reference_data=[],
            job_store=InMemoryJobStore(),
        )

    events = [getattr(record, "event", None) for record in caplog.records]
    assert "cas_job_started" in events
    assert "cas_job_completed" in events
    assert "Avery Example" not in caplog.text
    assert "ABCDE1234F" not in caplog.text
    assert "secret" not in caplog.text
    assert "123456.78" not in caplog.text

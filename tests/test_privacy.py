"""Step 6D tests: privacy and sensitive-data protection across flows."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import app.main as api
from app.changes import HistoricalComparisonService
from app.db.models import Holding, Job, Report, Result
from app.db.session import Base
from app.output.builder import build_cas_response
from app.privacy import redact_result_for_response, redact_sensitive_cas_payload
from app.services import batch_processor
from app.services.database_job_store import DatabaseJobStore
from app.services.job_store import InMemoryJobStore
from scripts.make_synthetic_cas import generate_dataset


RAW_PAN = "ABCDE1234F"
RAW_INVESTOR = "Avery Example"
RAW_FOLIO = "FOL10100"


def _private_processing_result(*, valid=True, complete=True):
    scheme = {
        "amc": "Example AMC",
        "scheme_name": "Example Fund",
        "scheme_code": "EX001",
        "isin": "INF000EXAMPLE1",
        "folio": RAW_FOLIO,
        "opening_units": 10.0,
        "closing_units": 12.0,
        "nav": 20.0,
        "valuation": 240.0,
        "transactions": [{
            "date": "2026-05-01",
            "type": "Purchase",
            "amount": 40.0,
            "units": 2.0,
            "nav": 20.0,
        }],
    }
    return {
        "filename": "statement.pdf",
        "cas_data": {
            "investor_name": RAW_INVESTOR,
            "pan": RAW_PAN,
            "statement_period": {"start": "2026-04-01", "end": "2026-06-30"},
            "schemes": [scheme],
        },
        "errors": (
            []
            if valid
            else [f"Example Fund (folio {RAW_FOLIO}): missing required field 'nav'"]
        ),
        "is_valid": valid,
        "is_complete": complete,
        "matching_result": {
            "matched": [{
                "cas_scheme": scheme,
                "match_method": "ISIN",
                "match_confidence": 100,
                "match_assumption": False,
                "match_status": "MATCHED",
                "reference_fund": {
                    "scheme_name": "Reference Fund",
                    "isin": "INF000EXAMPLE1",
                    "nav": 20.0,
                },
            }],
            "unmatched": [],
            "matched_count": 1,
            "unmatched_count": 0,
        },
        "transaction_analysis": {
            "investor_name": RAW_INVESTOR,
            "scheme_summaries": [{
                "isin": scheme["isin"],
                "folio": RAW_FOLIO,
                "scheme_name": scheme["scheme_name"],
                "total_purchase_amount": 40.0,
                "closing_units": 12.0,
                "units_match": True,
            }],
            "total_invested_amount": 40.0,
            "total_current_value": 240.0,
        },
        "switch_analysis": {"candidates": [], "total_potential_value": 0},
    }


# ---------------------------------------------------------------------------
# Central redaction utility
# ---------------------------------------------------------------------------


def test_redaction_nulls_sensitive_keys_but_preserves_shape_and_hashed_folio():
    payload = _private_processing_result()

    redacted = redact_sensitive_cas_payload(payload)

    assert redacted["cas_data"]["investor_name"] is None
    assert redacted["cas_data"]["pan"] is None
    assert redacted["cas_data"]["schemes"][0]["folio"] is None
    assert redacted["matching_result"]["matched"][0]["cas_scheme"]["folio"] is None
    assert redacted["transaction_analysis"]["investor_name"] is None
    assert redacted["transaction_analysis"]["scheme_summaries"][0]["folio"] is None
    # Required processing fields and metadata survive untouched.
    assert redacted["cas_data"]["statement_period"] == {
        "start": "2026-04-01", "end": "2026-06-30"
    }
    assert redacted["cas_data"]["schemes"][0]["closing_units"] == 12.0
    assert redacted["cas_data"]["schemes"][0]["transactions"][0]["units"] == 2.0
    assert redacted["matching_result"]["matched"][0]["reference_fund"]["isin"] == (
        "INF000EXAMPLE1"
    )
    assert redacted["is_complete"] is True
    hashed = hashlib.sha256(RAW_FOLIO.encode("utf-8")).hexdigest()
    preserved = {"folio_hash": hashed, "detail": f"folio hash {hashed}"}
    assert redact_sensitive_cas_payload(preserved) == preserved


def test_redaction_scrubs_sensitive_values_and_pan_text_from_messages():
    payload = {
        "pdf_password": "private-pass",
        "filename": "abcde1234f.pdf",
        "DETAIL": "retry private-pass",
        "errors": [
            f"Example Fund (folio {RAW_FOLIO}): missing required field 'nav'",
            f"Investor {RAW_INVESTOR} PAN {RAW_PAN} needs review",
        ],
        "warnings": [f"Unmatched holding under folio {RAW_FOLIO}"],
        "nested": [{"message": f"retry later for {RAW_INVESTOR}"}],
    }

    redacted = redact_sensitive_cas_payload(payload)

    assert redacted["pdf_password"] is None
    assert redacted["filename"] == "statement.pdf"
    assert redacted["DETAIL"] == "retry [REDACTED]"
    # Regression coverage: exact redacted message text, including a preserved
    # PAN label used as the investor-name boundary and scrubbing of an
    # unlabeled, nested occurrence of the captured investor name.
    assert redacted["errors"][0] == (
        "Example Fund (folio [REDACTED]): missing required field 'nav'"
    )
    assert redacted["errors"][1] == "Investor [REDACTED] PAN [REDACTED] needs review"
    assert redacted["warnings"][0] == "Unmatched holding under folio [REDACTED]"
    assert redacted["nested"][0]["message"] == "retry later for [REDACTED]"
    for text in (
        redacted["errors"][0],
        redacted["errors"][1],
        redacted["warnings"][0],
        redacted["nested"][0]["message"],
    ):
        assert RAW_FOLIO not in text
        assert RAW_INVESTOR not in text
        assert RAW_PAN not in text
        assert "[REDACTED]" in text


def test_redaction_handles_multiple_folio_message_formats():
    folio_hash = hashlib.sha256(RAW_FOLIO.encode("utf-8")).hexdigest()
    payload = {
        "errors": [
            "Example Fund - Direct Growth (folio FOL10100): missing required field 'nav'",
            "Scheme FOL/20001 needs review",
        ],
        "warnings": [
            "Unmatched holding under Folio: 12345678",
            "Retry folio 87654321/2 later",
            "Duplicate rows for folio FOL-1",
        ],
        "nested": [
            {"message": "Cedar Synthetic Scheme 1 holdings amount 999888.77 stay visible"},
            {"detail": f"folio hash {folio_hash} is preserved context"},
        ],
        "folio_hash": folio_hash,
    }

    redacted = redact_sensitive_cas_payload(payload)

    # The nested list intentionally mixes message-bearing keys; collect every
    # present text field instead of assuming one key per item.
    nested_texts = [
        text
        for item in redacted["nested"]
        for key in ("message", "detail")
        if isinstance(item.get(key), str)
        for text in (item[key],)
    ]
    scrubbed = redacted["errors"] + redacted["warnings"] + nested_texts
    for text in scrubbed:
        for raw in ("FOL10100", "FOL/20001", "12345678", "87654321/2", "FOL-1"):
            assert raw not in text
    for text in redacted["errors"] + redacted["warnings"]:
        assert "[REDACTED]" in text
    # Non-sensitive context survives: fund names, amounts and hashed folio
    # identities are not over-redacted.
    assert "Cedar Synthetic Scheme 1" in redacted["nested"][0]["message"]
    assert "999888.77" in redacted["nested"][0]["message"]
    assert folio_hash in redacted["nested"][1]["detail"]
    assert redacted["folio_hash"] == folio_hash


def test_redaction_removes_investor_names_from_labeled_message_context():
    payload = {
        "errors": [
            f"Investor {RAW_INVESTOR} PAN {RAW_PAN} needs review",
            f"Investor {RAW_INVESTOR} also holds folio {RAW_FOLIO}",
        ],
        "warnings": [
            "Statement prepared for investor: Meera Rao needs signature",
            "Investor A. B. Rao PAN ABCDE1234F pending signature",
        ],
        "message": (
            "Fund Cedar Synthetic Scheme 1 with ISIN INF000EXAMPLE1 and amount "
            "999888.77 remains fully readable"
        ),
        "detail": f"retry later for {RAW_INVESTOR}",
    }

    redacted = redact_sensitive_cas_payload(payload)

    # Regression: the PAN label survives as the investor-name boundary, the
    # PAN value is still redacted, and message structure is preserved.
    assert redacted["errors"][0] == "Investor [REDACTED] PAN [REDACTED] needs review"
    assert redacted["errors"][1] == "Investor [REDACTED] also holds folio [REDACTED]"
    assert redacted["warnings"][0] == (
        "Statement prepared for Investor [REDACTED] needs signature"
    )
    assert redacted["warnings"][1] == (
        "Investor [REDACTED] PAN [REDACTED] pending signature"
    )
    # Regression: the exact name captured from a labeled context is scrubbed
    # from unlabeled message fields as well, including nested ones.
    assert redacted["detail"] == "retry later for [REDACTED]"
    # Non-sensitive financial context survives untouched.
    assert redacted["message"] == (
        "Fund Cedar Synthetic Scheme 1 with ISIN INF000EXAMPLE1 and amount "
        "999888.77 remains fully readable"
    )
    for text in redacted["errors"] + redacted["warnings"] + [redacted["detail"]]:
        assert RAW_INVESTOR not in text
        assert "Meera Rao" not in text
        assert "A. B. Rao" not in text
        assert RAW_PAN not in text
        assert RAW_FOLIO not in text


def test_redaction_passes_non_dictionary_results_through_untouched():
    assert redact_result_for_response(None) is None
    with pytest.raises(TypeError):
        redact_sensitive_cas_payload(["not", "a", "dict"])


# ---------------------------------------------------------------------------
# Batch responses
# ---------------------------------------------------------------------------


def test_batch_response_redacts_raw_identifiers(monkeypatch):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _private_processing_result(),
    )

    response = batch_processor.process_cas_batch(
        [{"filename": "statement.pdf", "pdf_bytes": b"private pdf bytes"}],
        reference_data=[],
        job_store=InMemoryJobStore(),
    )

    row = response["results"][0]
    assert row["status"] == "success"
    serialized = json.dumps(response)
    for sensitive in (RAW_PAN, RAW_INVESTOR, RAW_FOLIO):
        assert sensitive not in serialized
    result = row["result"]
    assert "cas_data" in result
    assert result["cas_data"]["pan"] is None
    assert result["cas_data"]["investor_name"] is None
    assert result["cas_data"]["schemes"][0]["folio"] is None
    assert result["cas_data"]["schemes"][0]["closing_units"] == 12.0
    assert result["matching_result"]["matched_count"] == 1


def test_batch_failure_result_redacts_validation_errors(monkeypatch):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _private_processing_result(valid=False),
    )

    response = batch_processor.process_cas_batch(
        [{"filename": "invalid.pdf", "pdf_bytes": b"invalid pdf bytes"}],
        reference_data=[],
        job_store=InMemoryJobStore(),
    )

    row = response["results"][0]
    assert row["status"] == "failed"
    assert row["result"]["errors"]
    serialized = json.dumps(response)
    assert RAW_FOLIO not in serialized
    assert RAW_PAN not in serialized
    assert RAW_INVESTOR not in serialized


def test_duplicate_batch_response_stays_redacted(monkeypatch):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _private_processing_result(),
    )
    store = InMemoryJobStore()
    report = {"filename": "repeat.pdf", "pdf_bytes": b"repeat bytes"}

    first = batch_processor.process_cas_batch([report], [], job_store=store)
    second = batch_processor.process_cas_batch([report], [], job_store=store)

    assert second["results"][0]["duplicate"] is True
    serialized = json.dumps(second)
    for sensitive in (RAW_PAN, RAW_INVESTOR, RAW_FOLIO):
        assert sensitive not in serialized


# ---------------------------------------------------------------------------
# Database persistence
# ---------------------------------------------------------------------------


@pytest.fixture
def privacy_session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'privacy-test.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _persist_private_report(session_factory, monkeypatch, content, *, complete=True):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _private_processing_result(complete=complete),
    )
    store = DatabaseJobStore(session_factory)

    def report_values(report, file_hash):
        return {
            "filename": report["filename"],
            "file_hash": file_hash,
            "investor_ref": "OPAQUE-PRIVACY-INVESTOR",
        }

    return batch_processor.process_cas_batch(
        [{"filename": "persisted.pdf", "pdf_bytes": content}],
        reference_data=[],
        job_store=store,
        report_values_provider=report_values,
    )


def test_database_result_json_is_redacted_but_hashed_folio_persists(
    privacy_session_factory, monkeypatch
):
    response = _persist_private_report(
        privacy_session_factory, monkeypatch, b"first privacy pdf"
    )
    row = response["results"][0]
    assert row["status"] == "success"

    with privacy_session_factory() as session:
        job = session.get(Job, UUID(row["job"]["job_id"]))
        result_json = job.result.result_json
        serialized = json.dumps(result_json)
        for sensitive in (RAW_PAN, RAW_INVESTOR, RAW_FOLIO):
            assert sensitive not in serialized
        cas_data = result_json["cas_data"]
        assert cas_data["pan"] is None
        assert cas_data["investor_name"] is None
        assert cas_data["schemes"][0]["folio"] is None
        assert cas_data["statement_period"]["end"] == "2026-06-30"
        assert result_json["is_complete"] is True
        assert result_json["historical_changes"]["status"] == "FIRST_REPORT"

        holding = session.scalar(select(Holding))
        assert holding is not None
        assert holding.folio_hash == hashlib.sha256(RAW_FOLIO.encode("utf-8")).hexdigest()
        assert holding.closing_units == Decimal("12.000000")
        assert holding.valuation == Decimal("240.00")
        assert holding.isin == "INF000EXAMPLE1"


def test_failed_database_result_is_redacted_too(
    privacy_session_factory, monkeypatch
):
    monkeypatch.setattr(
        batch_processor,
        "process_cas_pdf",
        lambda *args, **kwargs: _private_processing_result(valid=False),
    )
    store = DatabaseJobStore(privacy_session_factory)

    def report_values(report, file_hash):
        return {
            "filename": report["filename"],
            "file_hash": file_hash,
            "investor_ref": "OPAQUE-PRIVACY-INVESTOR",
        }

    response = batch_processor.process_cas_batch(
        [{"filename": "failed.pdf", "pdf_bytes": b"failing privacy pdf"}],
        reference_data=[],
        job_store=store,
        report_values_provider=report_values,
    )

    row = response["results"][0]
    assert row["status"] == "failed"
    with privacy_session_factory() as session:
        job = session.get(Job, UUID(row["job"]["job_id"]))
        assert job.status == "FAILED"
        serialized = json.dumps(job.result.result_json)
        assert RAW_FOLIO not in serialized
        assert RAW_PAN not in serialized
        assert RAW_INVESTOR not in serialized


# ---------------------------------------------------------------------------
# API responses
# ---------------------------------------------------------------------------


def _dataset(tmp_path):
    return {pdf.stem: (pdf, expected) for pdf, expected in generate_dataset(tmp_path)}


def test_v1_upload_response_redacts_investor_identifiers(tmp_path):
    pdf_path, expected_path = _dataset(tmp_path)["cas_demo"]
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    raw_folios = [scheme["folio"] for scheme in expected["schemes"]]

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": (pdf_path.name, pdf_path.read_bytes(), "application/pdf")},
        )

    assert response.status_code == 200, response.text
    data = response.json()
    # Legacy shape preserved: cas_data remains present for consumers.
    assert "cas_data" in data
    assert data["cas_data"]["investor_name"] is None
    assert data["cas_data"]["pan"] is None
    for scheme in data["cas_data"]["schemes"]:
        assert scheme["folio"] is None
        assert scheme["closing_units"] is not None
    serialized = response.text
    assert RAW_PAN not in serialized
    assert "Avery Example" not in serialized
    for folio in raw_folios:
        assert folio not in serialized
    assert data["is_valid"] is True
    assert data["is_complete"] is True


def test_v2_upload_response_exposes_no_raw_identifiers(tmp_path):
    pdf_path, expected_path = _dataset(tmp_path)["cas_demo"]
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    raw_folios = [scheme["folio"] for scheme in expected["schemes"]]

    with TestClient(api.app) as client:
        response = client.post(
            "/v2/reports/upload",
            files={"file": (pdf_path.name, pdf_path.read_bytes(), "application/pdf")},
        )

    assert response.status_code == 200, response.text
    data = response.json()
    assert "cas_data" not in data
    assert data["is_complete"] is True
    assert data["schemes"][0]["cas"]["closing_units"] is not None
    serialized = response.text
    assert RAW_PAN not in serialized
    assert "Avery Example" not in serialized
    for folio in raw_folios:
        assert folio not in serialized


def test_v2_builder_output_remains_consumer_compatible_after_redaction():
    payload = _private_processing_result()
    redacted = redact_sensitive_cas_payload(payload)
    redacted["historical_changes"] = {
        "status": "COMPARED",
        "current_report_id": "report-current",
        "previous_report_id": "report-previous",
        "changes": [],
        "warnings": [],
    }

    response = build_cas_response(redacted)
    dumped = response.model_dump(mode="json")

    assert response.is_valid is True
    assert response.is_complete is True
    assert response.historical_changes.status == "COMPARED"
    assert response.schemes[0].match.status == "MATCHED"
    assert response.schemes[0].cas.closing_units == 12.0
    serialized = json.dumps(dumped)
    for sensitive in (RAW_PAN, RAW_INVESTOR, RAW_FOLIO):
        assert sensitive not in serialized


# ---------------------------------------------------------------------------
# Historical comparison compatibility
# ---------------------------------------------------------------------------


def test_redacted_persisted_results_still_support_historical_comparison(
    privacy_session_factory, monkeypatch
):
    def snapshot_rows(session, suffix, received_at):
        report = Report(
            file_hash=(suffix * 64)[:64],
            filename=f"report-{suffix}.pdf",
            investor_ref="OPAQUE-PRIVACY-INVESTOR",
            received_at=received_at,
        )
        session.add(report)
        session.flush()
        job = Job(
            report_id=report.id,
            status="COMPLETED",
            finished_at=received_at,
        )
        session.add(job)
        session.flush()
        session.add(Result(
            job_id=job.id,
            result_json=redact_sensitive_cas_payload(_private_processing_result()),
        ))
        session.add(Holding(
            report_id=report.id,
            amc="Example AMC",
            scheme_name="Example Fund",
            isin="INF000EXAMPLE1",
            folio_hash=hashlib.sha256(RAW_FOLIO.encode("utf-8")).hexdigest(),
            closing_units=Decimal(f"{10 + int(suffix)}.000000"),
            closing_nav=Decimal("20.000000"),
            valuation=Decimal("200.00"),
        ))
        session.flush()
        return report

    now = datetime.now(timezone.utc)
    with privacy_session_factory() as session:
        previous = snapshot_rows(session, "1", now - timedelta(days=1))
        current = snapshot_rows(session, "2", now)

        result = HistoricalComparisonService(session).compare_report(
            current.id, "OPAQUE-PRIVACY-INVESTOR"
        )

    assert result.status == "COMPARED"
    assert result.previous_report_id == previous.id
    assert {change.change_type for change in result.changes} >= {"UNITS_INCREASED"}

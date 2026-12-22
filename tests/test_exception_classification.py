"""Phase 7.2: single authoritative exception and outcome classification."""

import pytest

from app.arbitrage.reference_errors import ReferenceNAVConflictError
from app.extraction.pdf_reader import (
    PDFPasswordIncorrectError,
    PDFPasswordRequiredError,
    PDFOCRRequiredError,
    PDFReadError,
)
from app.services.application_service import (
    batch_outcome_failure,
    direct_exception_failure,
)
from app.services.batch_processor import (
    classify_report_exception,
    http_failure_for_code,
)
from app.services.cas_processor import (
    EmptyPDFTextError,
    FundMatchingExecutionError,
)
from app.services.fund_matcher import InvalidCASDataError, ReferenceDataError
from app.upload_security import PDFUploadTooLargeError


class _SpecificValueError(ValueError):
    """Subclass proving specific ValueError rows win over the generic row."""


@pytest.mark.parametrize(
    ("exc", "code", "status", "detail"),
    [
        (PDFUploadTooLargeError("x"), "upload_too_large", 413,
         "Uploaded PDF exceeds the maximum allowed size"),
        (ReferenceDataError("x"), "reference_data_error", 503,
         "Fund reference data is unavailable or invalid"),
        (PDFPasswordRequiredError("x"), "pdf_error", 400,
         "This PDF is password-protected; provide its password"),
        (PDFPasswordIncorrectError("x"), "pdf_error", 400,
         "The PDF password is incorrect"),
        (PDFOCRRequiredError("x"), "ocr_required", 400,
         "Scanned PDF content cannot be processed; OCR is required"),
        (PDFReadError("x"), "pdf_error", 400,
         "The PDF is corrupted or cannot be read"),
        (EmptyPDFTextError("x"), "empty_pdf", 400,
         "Could not extract text from PDF"),
        (InvalidCASDataError("x"), "invalid_cas", 422,
         "CAS data is invalid for fund matching"),
        (FundMatchingExecutionError(), "matching_error", 500,
         "Fund matching could not be completed"),
        (_SpecificValueError("x"), "invalid_report", 400,
         "CAS document is invalid or unsupported"),
        (RuntimeError("x"), "processing_error", 500,
         "CAS processing could not be completed"),
        (ReferenceNAVConflictError("x"), "processing_error", 500,
         "CAS processing could not be completed"),
    ],
)
def test_shared_classifier_drives_direct_http_outcomes(exc, code, status, detail):
    classification = classify_report_exception(exc)

    assert classification.code == code
    assert classification.direct_http_status == status
    assert classification.direct_http_detail == detail
    assert direct_exception_failure(exc) == (status, detail)


def test_classifier_preserves_batch_messages_and_empty_pdf_batch_status():
    password_required = classify_report_exception(PDFPasswordRequiredError("x"))
    assert password_required.message == "This PDF requires a password"

    incorrect = classify_report_exception(PDFPasswordIncorrectError("x"))
    assert incorrect.message == "The PDF password is incorrect"

    corrupted = classify_report_exception(PDFReadError("x"))
    assert corrupted.message == "The PDF is corrupted or cannot be read"

    empty = classify_report_exception(EmptyPDFTextError("x"))
    assert empty.message == "No readable CAS text was found in the PDF"
    # The empty_pdf code surfaces as 422 on the persistent batch-row path
    # while remaining a direct-path 400.
    assert http_failure_for_code("empty_pdf") == (
        422, "Could not extract text from PDF"
    )
    assert http_failure_for_code("invalid_cas") == (
        422, "CAS data is invalid for fund matching"
    )
    assert http_failure_for_code("upload_too_large") == (
        413, "Uploaded PDF exceeds the maximum allowed size"
    )
    assert http_failure_for_code("job_store_error") is None


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("invalid_cas", 422),
        ("pdf_error", 400),
        ("empty_pdf", 422),
        ("invalid_report", 400),
        ("upload_too_large", 413),
        ("reference_data_error", 503),
    ],
)
def test_batch_row_codes_reuse_shared_classifier_statuses(code, status):
    assert batch_outcome_failure({
        "status": "failed", "error": {"code": code}
    }) == (status, "The request could not be processed", code)


def test_batch_row_special_and_unknown_codes_keep_previous_outcomes():
    assert batch_outcome_failure({"status": "in_progress"}) == (
        409, "The request could not be processed", "job_already_running"
    )
    assert batch_outcome_failure({
        "status": "failed", "error": {"code": "job_not_claimable"}
    }) == (409, "The request could not be processed", "job_not_claimable")
    assert batch_outcome_failure({
        "status": "failed", "error": {"code": "job_store_error"}
    }) == (503, "The request could not be processed", "job_store_error")
    assert batch_outcome_failure({"status": "failed"}) == (
        500, "The request could not be processed", None
    )
    assert batch_outcome_failure({
        "status": "failed", "error": {"code": "unexpected_code"}
    }) == (500, "The request could not be processed", "unexpected_code")


def test_batch_failure_rows_carry_classifier_code_and_message(monkeypatch):
    from app.services import batch_processor

    def failing_processor(pdf_path, filename, **kwargs):
        raise PDFReadError("controlled failure")

    monkeypatch.setattr(batch_processor, "process_cas_pdf", failing_processor)
    response = batch_processor.process_cas_batch(
        [{"filename": "corrupted.pdf", "pdf_bytes": b"not a pdf"}],
        reference_data=[],
        job_store=batch_processor.InMemoryJobStore(),
    )

    row = response["results"][0]
    assert row["status"] == "failed"
    assert row["error"]["code"] == "pdf_error"
    assert row["error"]["message"] == "The PDF is corrupted or cannot be read"

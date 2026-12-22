"""Phase 6 tests: unified CAS application service orchestration."""

import asyncio
import logging

import pytest

from app.arbitrage.reference_errors import ReferenceNAVConflictError
from app.extraction.pdf_reader import (
    PDFPasswordIncorrectError,
    PDFPasswordRequiredError,
    PDFOCRRequiredError,
    PDFReadError,
)
from app.output.builder import build_cas_response
from app.privacy import redact_result_for_response
from app.services.application_service import (
    CASApplicationService,
    batch_outcome_failure,
    create_reference_provider,
    direct_exception_failure,
)
from app.services.cas_processor import (
    EmptyPDFTextError,
    FundMatchingExecutionError,
)
from app.services.fund_matcher import InvalidCASDataError, ReferenceDataError


RAW_PAN = "ABCDE1234F"
RAW_INVESTOR = "Avery Example"
RAW_FOLIO = "FOL10100"


class _Settings:
    def __init__(self, *, persistent=False):
        self.PERSISTENT_UPLOADS_ENABLED = persistent


class _FakeReferenceProvider:
    source = "provider-a"

    def __init__(self, rows=None, nav=None, nav_error=None):
        self.rows = rows or [{"isin": "INF000EXAMPLE1", "nav": 10.0}]
        self.nav = nav or {"isin": "INF000EXAMPLE1", "nav": 10.25}
        self.nav_error = nav_error
        self.nav_calls = []

    def get_reference_data(self):
        return self.rows

    def get_nav_on_or_before(self, isin, statement_date, source=None):
        self.nav_calls.append((isin, statement_date, source))
        if self.nav_error is not None:
            raise self.nav_error
        return self.nav


def _private_payload(*, valid=True, complete=True):
    return {
        "filename": "statement.pdf",
        "cas_data": {
            "investor_name": RAW_INVESTOR,
            "pan": RAW_PAN,
            "statement_period": {"start": "2026-04-01", "end": "2026-06-30"},
            "schemes": [{
                "amc": "Example AMC",
                "scheme_name": "Example Fund",
                "isin": "INF000EXAMPLE1",
                "folio": RAW_FOLIO,
                "closing_units": 12.0,
                "nav": 20.0,
                "valuation": 240.0,
                "transactions": [],
            }],
        },
        "errors": [] if valid else [f"folio {RAW_FOLIO} invalid"],
        "is_valid": valid,
        "is_complete": complete,
        "matching_result": {"matched_count": 1, "unmatched_count": 0},
        "transaction_analysis": {},
        "switch_analysis": {},
    }


def _service(**overrides):
    settings = overrides.pop("settings", None)
    defaults = dict(
        settings=settings if settings is not None else _Settings(),
        batch_runner=overrides.pop("batch_runner", None) or (lambda *a, **k: None),
        processor=overrides.pop("processor", None) or (lambda *a, **k: None),
        job_store_factory=overrides.pop("job_store_factory", None) or (lambda: object()),
        reference_provider_factory=(
            overrides.pop("reference_provider_factory", None) or (lambda: None)
        ),
        investor_ref_resolver=overrides.pop("investor_ref_resolver", None),
        redactor=overrides.pop("redactor", None) or redact_result_for_response,
    )
    defaults.update(overrides)
    return CASApplicationService(**defaults)


def _run(outcome_coroutine):
    return asyncio.run(outcome_coroutine)


# ---------------------------------------------------------------------------
# 1. Dependency injection and validation
# ---------------------------------------------------------------------------


def test_service_validates_injected_dependencies():
    with pytest.raises(TypeError, match="batch_runner"):
        CASApplicationService(
            settings=_Settings(),
            batch_runner="not-callable",
            processor=lambda *a, **k: None,
            job_store_factory=lambda: object(),
            reference_provider_factory=lambda: None,
        )
    with pytest.raises(TypeError, match="processor"):
        CASApplicationService(
            settings=_Settings(),
            batch_runner=lambda *a, **k: None,
            processor=None,
            job_store_factory=lambda: object(),
            reference_provider_factory=lambda: None,
        )
    with pytest.raises(TypeError, match="job_store_factory"):
        CASApplicationService(
            settings=_Settings(),
            batch_runner=lambda *a, **k: None,
            processor=lambda *a, **k: None,
            job_store_factory=123,
            reference_provider_factory=lambda: None,
        )
    with pytest.raises(TypeError, match="reference_provider_factory"):
        CASApplicationService(
            settings=_Settings(),
            batch_runner=lambda *a, **k: None,
            processor=lambda *a, **k: None,
            job_store_factory=lambda: object(),
            reference_provider_factory="nope",
        )
    with pytest.raises(TypeError, match="investor_ref_resolver"):
        CASApplicationService(
            settings=_Settings(),
            batch_runner=lambda *a, **k: None,
            processor=lambda *a, **k: None,
            job_store_factory=lambda: object(),
            reference_provider_factory=lambda: None,
            investor_ref_resolver=17,
        )
    with pytest.raises(TypeError, match="redactor"):
        CASApplicationService(
            settings=_Settings(),
            batch_runner=lambda *a, **k: None,
            processor=lambda *a, **k: None,
            job_store_factory=lambda: object(),
            reference_provider_factory=lambda: None,
            redactor=object(),
        )
    with pytest.raises(ValueError, match="settings"):
        CASApplicationService(settings=None)


def test_service_rejects_explicit_none_for_required_callables():
    base = dict(
        settings=_Settings(),
        batch_runner=lambda *a, **k: None,
        processor=lambda *a, **k: None,
        job_store_factory=lambda: object(),
        reference_provider_factory=lambda: None,
    )
    for field in (
        "batch_runner", "processor", "job_store_factory",
        "reference_provider_factory", "redactor",
    ):
        with pytest.raises(TypeError, match=field):
            CASApplicationService(**{**base, field: None})


def test_service_uses_documented_defaults_when_dependencies_omitted():
    service = CASApplicationService(settings=_Settings())

    from app.privacy import redact_result_for_response as default_redactor
    from app.services.application_service import (
        create_database_job_store as default_store_factory,
        create_reference_provider as default_provider_factory,
    )
    from app.services.batch_processor import process_cas_batch
    from app.services.cas_processor import process_cas_pdf

    assert service._batch_runner is process_cas_batch
    assert service._processor is process_cas_pdf
    assert service._job_store_factory is default_store_factory
    assert service._reference_provider_factory is default_provider_factory
    assert service._redactor is default_redactor
    # Optional trusted-identity dependency remains legitimately absent.
    assert service._investor_ref_resolver is None


def test_settings_dependency_contract_is_strict():
    from app.config import settings as app_settings

    omitted = CASApplicationService()
    assert omitted._settings is app_settings

    provided = _Settings(persistent=True)
    assert CASApplicationService(settings=provided)._settings is provided

    with pytest.raises(ValueError, match="settings"):
        CASApplicationService(settings=None)


def test_service_accepts_valid_injectables_without_running_them():
    resolver_calls = []

    def resolver(request):
        resolver_calls.append(request)
        return "TRUSTED-REF"

    service = _service(investor_ref_resolver=resolver)
    assert service is not None

    outcome = _run(service.process_upload(
        pdf_path="unused.pdf", filename="statement.pdf"
    ))
    assert resolver_calls == []
    assert outcome.error_code == "processing_result_missing"


# ---------------------------------------------------------------------------
# 2. Persistent processing success, factory invocation, provider forwarding
# ---------------------------------------------------------------------------


def test_persistent_success_returns_payload_and_forwards_dependencies():
    factory_calls = []
    batch_calls = []
    payload = _private_payload()

    def batch_runner(reports, **kwargs):
        batch_calls.append((reports, kwargs))
        return {"results": [{"status": "success", "result": payload}]}

    def factory():
        factory_calls.append(True)
        return object()

    service = _service(
        settings=_Settings(persistent=True),
        batch_runner=batch_runner,
        job_store_factory=factory,
        investor_ref_resolver=lambda request: "TRUSTED-ACCOUNT-42",
        redactor=lambda result: pytest.fail("persistent results must not be re-redacted"),
    )

    provider = _FakeReferenceProvider()
    outcome = _run(service.process_upload(
        pdf_path="stored.pdf",
        filename="statement.pdf",
        password="secret",
        request=object(),
        reference_provider=provider,
    ))

    assert outcome.succeeded
    assert outcome.result is payload
    assert factory_calls == [True]
    reports, kwargs = batch_calls[0]
    assert len(batch_calls) == 1
    assert reports == [{
        "filename": "statement.pdf",
        "pdf_path": "stored.pdf",
        "password": "secret",
    }]
    assert kwargs["database_reference_provider"] is provider
    assert kwargs["job_store"] is not None
    report_values = kwargs["report_values_provider"](
        {"filename": "statement.pdf"}, "f" * 64
    )
    assert report_values == {
        "filename": "statement.pdf",
        "file_hash": "f" * 64,
        "investor_ref": "TRUSTED-ACCOUNT-42",
    }


def test_persistent_identity_resolver_may_be_async():
    async def resolver(request):
        return "TRUSTED-ASYNC-REF"

    service = _service(
        settings=_Settings(persistent=True),
        batch_runner=lambda reports, **kwargs: {
            "results": [{"status": "success", "result": _private_payload()}]
        },
        investor_ref_resolver=resolver,
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf", request=object()
    ))
    assert outcome.succeeded


# ---------------------------------------------------------------------------
# 3-5. Identity fail-closed behaviour before job-store creation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("identity", [None, "   ", "ABCDE1234F", "acct-abcde1234f", "bad\x00id", "x" * 101, 42, b"opaque"])
def test_invalid_identity_fails_closed_before_job_store_creation(identity):
    factory_calls = []

    service = _service(
        settings=_Settings(persistent=True),
        batch_runner=lambda reports, **kwargs: pytest.fail("batch ran without identity"),
        job_store_factory=lambda: factory_calls.append(True),
        investor_ref_resolver=(lambda request: identity) if identity is not None else None,
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf", request=object()
    ))

    assert outcome.succeeded is False
    assert outcome.status_code == 503
    assert outcome.detail == "The request could not be processed"
    assert outcome.error_code == "identity_unavailable"
    assert factory_calls == []


def test_identity_resolver_failure_fails_closed_before_factory():
    factory_calls = []

    def resolver(request):
        raise RuntimeError("internal identity-provider detail")

    service = _service(
        settings=_Settings(persistent=True),
        batch_runner=lambda reports, **kwargs: pytest.fail("batch ran without identity"),
        job_store_factory=lambda: factory_calls.append(True),
        investor_ref_resolver=resolver,
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf", request=object()
    ))

    assert outcome.status_code == 503
    assert outcome.error_code == "identity_unavailable"
    assert "internal identity-provider detail" not in (outcome.detail or "")
    assert factory_calls == []


def test_job_store_factory_failure_maps_to_persistent_unavailable():
    def factory():
        raise RuntimeError("database unavailable")

    service = _service(
        settings=_Settings(persistent=True),
        batch_runner=lambda reports, **kwargs: pytest.fail("batch ran without a store"),
        job_store_factory=factory,
        investor_ref_resolver=lambda request: "TRUSTED-REF",
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf", request=object()
    ))

    assert outcome.status_code == 503
    assert outcome.detail == "The request could not be processed"
    assert outcome.error_code == "persistent_processing_unavailable"


def test_batch_runner_failure_maps_to_persistent_unavailable():
    def batch_runner(reports, **kwargs):
        raise RuntimeError("internal batch detail")

    service = _service(
        settings=_Settings(persistent=True),
        batch_runner=batch_runner,
        investor_ref_resolver=lambda request: "TRUSTED-REF",
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf", request=object()
    ))

    assert outcome.status_code == 503
    assert outcome.error_code == "persistent_processing_unavailable"
    assert "internal batch detail" not in (outcome.detail or "")


# ---------------------------------------------------------------------------
# 8-9. Persistent failure and duplicate/outcome mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "expected_status", "expected_code"),
    [
        ({"status": "in_progress"}, 409, "job_already_running"),
        (
            {"status": "failed", "error": {"code": "job_already_running"}},
            409, "job_already_running",
        ),
        (
            {"status": "failed", "error": {"code": "job_not_claimable"}},
            409, "job_not_claimable",
        ),
        (
            {"status": "failed", "error": {"code": "job_claim_rejected"}},
            409, "job_claim_rejected",
        ),
        (
            {"status": "failed", "error": {"code": "invalid_cas"}},
            422, "invalid_cas",
        ),
        (
            {"status": "failed", "error": {"code": "pdf_error"}},
            400, "pdf_error",
        ),
        (
            {"status": "failed", "error": {"code": "empty_pdf"}},
            422, "empty_pdf",
        ),
        (
            {"status": "failed", "error": {"code": "invalid_report"}},
            400, "invalid_report",
        ),
        (
            {"status": "failed", "error": {"code": "upload_too_large"}},
            413, "upload_too_large",
        ),
        (
            {"status": "failed", "error": {"code": "job_store_error"}},
            503, "job_store_error",
        ),
        (
            {"status": "failed", "error": {"code": "reference_data_error"}},
            503, "reference_data_error",
        ),
        (
            {"status": "failed", "error": {"code": "unexpected_code"}},
            500, "unexpected_code",
        ),
    ],
)
def test_persistent_failure_rows_map_to_typed_outcomes(row, expected_status, expected_code):
    service = _service(
        settings=_Settings(persistent=True),
        batch_runner=lambda reports, **kwargs: {"results": [row]},
        investor_ref_resolver=lambda request: "TRUSTED-REF",
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf", request=object()
    ))

    assert outcome.status_code == expected_status
    assert outcome.error_code == expected_code
    assert outcome.detail == "The request could not be processed"


def test_persistent_malformed_batch_and_missing_result_map_to_503():
    resolver = lambda request: "TRUSTED-REF"  # noqa: E731

    for batch_result in (
        None,
        {},
        {"results": []},
        {"results": [{"status": "success"}, {"status": "success"}]},
        {"results": ["not-a-dict"]},
    ):
        service = _service(
            settings=_Settings(persistent=True),
            batch_runner=lambda reports, kwargs_batch=batch_result, **kwargs: kwargs_batch,
            investor_ref_resolver=resolver,
        )
        outcome = _run(service.process_upload(
            pdf_path="stored.pdf", filename="statement.pdf", request=object()
        ))
        assert outcome.status_code == 503
        assert outcome.error_code == "persistent_batch_unavailable"

    service = _service(
        settings=_Settings(persistent=True),
        batch_runner=lambda reports, **kwargs: {
            "results": [{"status": "success", "result": None}]
        },
        investor_ref_resolver=resolver,
    )
    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf", request=object()
    ))
    assert outcome.status_code == 503
    assert outcome.error_code == "persistent_result_missing"


def test_persistent_duplicate_success_reuses_stored_result_without_redaction():
    stored = dict(_private_payload())
    stored["cas_data"]["pan"] = None
    stored["cas_data"]["investor_name"] = None
    stored["cas_data"]["schemes"][0]["folio"] = None

    service = _service(
        settings=_Settings(persistent=True),
        batch_runner=lambda reports, **kwargs: {
            "results": [{
                "status": "success",
                "duplicate": True,
                "result": stored,
            }]
        },
        investor_ref_resolver=lambda request: "TRUSTED-REF",
        redactor=lambda result: pytest.fail("duplicate reuse must not re-redact"),
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf", request=object()
    ))
    assert outcome.result is stored
    assert outcome.result["cas_data"]["pan"] is None
    assert outcome.result["cas_data"]["investor_name"] is None
    assert outcome.result["cas_data"]["schemes"][0]["folio"] is None


# ---------------------------------------------------------------------------
# 10-12. Nonpersistent processing: CSV fallback, database provider, NAV lookup
# ---------------------------------------------------------------------------


def test_nonpersistent_csv_fallback_calls_processor_directly_and_redacts():
    processor_calls = []

    def processor(pdf_path, filename, **kwargs):
        processor_calls.append((pdf_path, filename, kwargs))
        return _private_payload()

    service = _service(
        settings=_Settings(persistent=False),
        processor=processor,
        reference_provider_factory=lambda: None,
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf", password="secret"
    ))

    assert processor_calls == [("stored.pdf", "statement.pdf", {"password": "secret"})]
    assert outcome.succeeded
    result = outcome.result
    assert result["cas_data"]["pan"] is None
    assert result["cas_data"]["investor_name"] is None
    assert result["cas_data"]["schemes"][0]["folio"] is None
    assert result["cas_data"]["schemes"][0]["closing_units"] == 12.0
    assert result["cas_data"]["statement_period"]["end"] == "2026-06-30"
    assert result["is_complete"] is True


def test_nonpersistent_database_provider_supplies_rows_and_nav_lookup():
    processor_calls = []
    provider = _FakeReferenceProvider(
        rows=[{"isin": "INF000EXAMPLE1", "nav": 10.0}],
        nav={"isin": "INF000EXAMPLE1", "nav": 10.25, "nav_date": "2026-06-15"},
    )

    def processor(pdf_path, filename, **kwargs):
        processor_calls.append(kwargs)
        return _private_payload()

    service = _service(
        settings=_Settings(persistent=False),
        processor=processor,
        reference_provider_factory=lambda: provider,
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf", reference_provider=None
    ))

    kwargs = processor_calls[0]
    assert kwargs["reference_data"] == provider.rows
    assert kwargs["reference_source"] == "provider-a"
    lookup = kwargs["reference_nav_lookup"]
    observation = lookup("INF000EXAMPLE1", "2026-06-30", "provider-a")
    assert observation["nav"] == 10.25
    assert provider.nav_calls == [("INF000EXAMPLE1", "2026-06-30", "provider-a")]
    assert outcome.succeeded


def test_nav_lookup_wraps_backend_errors_and_preserves_conflicts():
    from datetime import date

    conflicting = _FakeReferenceProvider(
        nav_error=ReferenceNAVConflictError("conflicting sources")
    )
    failing = _FakeReferenceProvider(nav_error=RuntimeError("database detail"))

    conflict_lookup = CASApplicationService._nav_lookup(conflicting)
    with pytest.raises(ReferenceNAVConflictError):
        conflict_lookup("INF000EXAMPLE1", date(2026, 6, 30), "provider-a")

    failing_lookup = CASApplicationService._nav_lookup(failing)
    with pytest.raises(ReferenceDataError):
        failing_lookup("INF000EXAMPLE1", date(2026, 6, 30), "provider-a")


def test_reference_row_loading_wraps_backend_errors_only():
    class BrokenProvider:
        source = "provider-a"

        def get_reference_data(self):
            raise RuntimeError("database detail")

    with pytest.raises(ReferenceDataError):
        CASApplicationService._load_reference_rows(BrokenProvider())

    provider = _FakeReferenceProvider()
    assert CASApplicationService._load_reference_rows(provider) == provider.rows


def test_reference_provider_factory_construction_failure_maps_to_503():
    def factory():
        raise RuntimeError("session factory unavailable")

    service = _service(
        settings=_Settings(persistent=False),
        processor=lambda *a, **k: pytest.fail("processing ran without reference data"),
        reference_provider_factory=factory,
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf"
    ))

    assert outcome.status_code == 503
    assert outcome.detail == "Fund reference data is unavailable or invalid"
    assert outcome.error_code == "reference_provider_unavailable"


def test_configured_reference_provider_dependency_bypasses_factory(monkeypatch):
    processor_calls = []
    provider = _FakeReferenceProvider()

    def processor(pdf_path, filename, **kwargs):
        processor_calls.append(kwargs)
        return _private_payload()

    service = _service(
        settings=_Settings(persistent=False),
        processor=processor,
        reference_provider_factory=lambda: pytest.fail("factory must not run"),
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf",
        filename="statement.pdf",
        reference_provider=provider,
    ))

    assert processor_calls[0]["reference_source"] == "provider-a"
    assert outcome.succeeded


# ---------------------------------------------------------------------------
# 13-14. Privacy-safe outcomes and typed exception mapping
# ---------------------------------------------------------------------------


def test_failure_details_never_expose_sensitive_values():
    service = _service(
        settings=_Settings(persistent=True),
        batch_runner=lambda reports, **kwargs: {
            "results": [{
                "status": "failed",
                "error": {
                    "code": "invalid_cas",
                    "message": f"internal detail for {RAW_PAN} folio {RAW_FOLIO}",
                },
            }]
        },
        investor_ref_resolver=lambda request: "TRUSTED-REF",
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf", request=object()
    ))

    assert outcome.status_code == 422
    for sensitive in (RAW_PAN, RAW_FOLIO, RAW_INVESTOR):
        assert sensitive not in (outcome.detail or "")


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_detail"),
    [
        (PDFPasswordRequiredError("x"), 400, "This PDF is password-protected; provide its password"),
        (PDFPasswordIncorrectError("x"), 400, "The PDF password is incorrect"),
        (PDFOCRRequiredError("x"), 400, "Scanned PDF content cannot be processed; OCR is required"),
        (PDFReadError("x"), 400, "The PDF is corrupted or cannot be read"),
        (EmptyPDFTextError("x"), 400, "Could not extract text from PDF"),
        (ReferenceDataError("x"), 503, "Fund reference data is unavailable or invalid"),
        (InvalidCASDataError("x"), 422, "CAS data is invalid for fund matching"),
        (FundMatchingExecutionError(), 500, "Fund matching could not be completed"),
        (ValueError(f"Malformed transaction line: PAN {RAW_PAN}"), 400, "CAS document is invalid or unsupported"),
        (RuntimeError("internal stack detail"), 500, "CAS processing could not be completed"),
    ],
)
def test_direct_exception_mapping_is_typed_and_safe(exc, expected_status, expected_detail):
    assert direct_exception_failure(exc) == (expected_status, expected_detail)

    def processor(pdf_path, filename, **kwargs):
        raise exc

    service = _service(
        settings=_Settings(persistent=False),
        processor=processor,
        reference_provider_factory=lambda: None,
    )

    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf"
    ))

    assert outcome.status_code == expected_status
    assert outcome.detail == expected_detail
    assert outcome.error_code == (
        type(exc).__name__ if expected_status == 500 else None
    )
    assert "internal stack detail" not in (outcome.detail or "")
    assert RAW_PAN not in (outcome.detail or "")


def test_batch_outcome_failure_table_is_centralised():
    assert batch_outcome_failure({"status": "in_progress"}) == (
        409, "The request could not be processed", "job_already_running"
    )
    assert batch_outcome_failure({
        "status": "failed", "error": {"code": "invalid_cas"}
    }) == (422, "The request could not be processed", "invalid_cas")
    assert batch_outcome_failure({"status": "failed"}) == (
        500, "The request could not be processed", None
    )


def test_default_reference_provider_factory_returns_none_without_source(monkeypatch):
    from app.config import settings as app_settings

    monkeypatch.setattr(app_settings, "ARBITRAGE_REFERENCE_SOURCE", None)
    assert create_reference_provider() is None


def test_outcome_logging_uses_safe_fields(monkeypatch, caplog):
    payload = _private_payload()
    service = _service(
        settings=_Settings(persistent=True),
        batch_runner=lambda reports, **kwargs: {
            "results": [{"status": "success", "result": payload}]
        },
        investor_ref_resolver=lambda request: "TRUSTED-REF",
    )
    with caplog.at_level(logging.INFO):
        _run(service.process_upload(
            pdf_path="stored.pdf", filename="statement.pdf", request=object()
        ))
    events = [getattr(record, "event", None) for record in caplog.records]
    assert "cas_processing_completed" in events
    assert RAW_PAN not in caplog.text
    assert RAW_INVESTOR not in caplog.text

    failing = _service(
        settings=_Settings(persistent=False),
        processor=lambda *a, **k: (_ for _ in ()).throw(PDFReadError("x")),
        reference_provider_factory=lambda: None,
    )
    with caplog.at_level(logging.ERROR):
        _run(failing.process_upload(
            pdf_path="stored.pdf", filename="statement.pdf"
        ))
    failure_events = [
        (getattr(record, "event", None), getattr(record, "error_code", None))
        for record in caplog.records
    ]
    assert ("cas_processing_failed", None) in failure_events


def test_service_result_feeds_existing_v2_builder(monkeypatch):
    payload = redact_result_for_response(_private_payload())
    payload["historical_changes"] = {
        "status": "FIRST_REPORT",
        "current_report_id": "report-current",
        "previous_report_id": None,
        "changes": [],
        "warnings": [],
    }
    service = _service(
        settings=_Settings(persistent=True),
        batch_runner=lambda reports, **kwargs: {
            "results": [{"status": "success", "result": payload}]
        },
        investor_ref_resolver=lambda request: "TRUSTED-REF",
    )
    outcome = _run(service.process_upload(
        pdf_path="stored.pdf", filename="statement.pdf", request=object()
    ))

    response = build_cas_response(outcome.result)
    assert response.is_complete is True
    assert response.historical_changes.status == "FIRST_REPORT"
    assert response.schemes[0].cas.closing_units == 12.0

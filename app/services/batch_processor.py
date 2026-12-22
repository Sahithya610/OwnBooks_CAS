"""Process multiple CAS PDFs independently with one shared reference index."""

import hashlib
import hmac
import json
import os
import logging
import secrets
import tempfile
import time
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Protocol

from app.extraction.pdf_reader import (
    PDFPasswordIncorrectError,
    PDFPasswordRequiredError,
    PDFOCRRequiredError,
    PDFReadError,
)
from app.services.cas_processor import (
    EmptyPDFTextError,
    FundMatchingExecutionError,
    process_cas_pdf,
)
from app.services.fund_matcher import (
    InvalidCASDataError,
    ReferenceDataError,
    build_reference_match_index,
    load_default_reference_data,
)
from app.services.job_store import DATABASE_JOB_STATUS, InMemoryJobStore
from app.privacy import redact_filename, redact_result_for_response, validate_investor_ref
from app.upload_security import (
    PDFUploadTooLargeError,
    get_max_pdf_upload_size_bytes,
    sanitize_pdf_filename,
)


DEFAULT_JOB_STORE = InMemoryJobStore()
DEFAULT_PROCESSING_CONFIG = {"pipeline_version": 1}
_PASSWORD_FINGERPRINT_KEY = secrets.token_bytes(32)
logger = logging.getLogger(__name__)


class DatabaseReferenceProvider(Protocol):
    """Database reference interface consumed by the batch processor."""

    source: str

    def get_reference_data(self) -> list[dict[str, Any]]: ...

    def get_nav_on_or_before(
        self, isin: str, statement_date: date, source: str | None = None
    ) -> dict[str, Any] | None: ...


def _json_default(value):
    """Convert Decimal values only when producing the JSON batch response."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Batch result contains a non-finite Decimal")
        return float(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _stable_fingerprint(value, *, sort_records=False):
    try:
        if sort_records and isinstance(value, (list, tuple)):
            serialized_records = sorted(
                json.dumps(
                    record,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=True,
                    default=str,
                )
                for record in value
            )
            payload = json.dumps(serialized_records, separators=(",", ":"))
        else:
            payload = json.dumps(
                value,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=True,
                default=str,
            )
    except (TypeError, ValueError):
        payload = repr(value)
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()


def _input_file_hash(report):
    if isinstance(report, dict):
        content = report.get("pdf_bytes", report.get("content"))
        if isinstance(content, (bytes, bytearray)):
            if len(content) > get_max_pdf_upload_size_bytes():
                return _stable_fingerprint({
                    "oversized_content_bytes": len(content),
                    "prefix_sha256": hashlib.sha256(content[:1024]).hexdigest(),
                })
            return hashlib.sha256(content).hexdigest()

        path = report.get("pdf_path", report.get("path"))
        if path is not None:
            digest = hashlib.sha256()
            try:
                stat = os.stat(path)
                if stat.st_size > get_max_pdf_upload_size_bytes():
                    return _stable_fingerprint({
                        "oversized_path_bytes": stat.st_size,
                        "modified_ns": stat.st_mtime_ns,
                    })
                with open(path, "rb") as source:
                    for block in iter(lambda: source.read(1024 * 1024), b""):
                        digest.update(block)
                return digest.hexdigest()
            except (OSError, TypeError, ValueError):
                # Failed inputs still receive a stable, opaque job identity.
                return _stable_fingerprint({
                    "unreadable_path": (
                        os.fspath(path)
                        if isinstance(path, os.PathLike)
                        else str(path)
                    )
                })

    # Malformed records are tracked without including passwords or record data.
    safe_descriptor = {
        "input_type": type(report).__name__,
        "filename": report.get("filename") if isinstance(report, dict) else None,
        "pdf_content_type": (
            type(report.get("pdf_bytes", report.get("content"))).__name__
            if isinstance(report, dict)
            else None
        ),
    }
    return _stable_fingerprint(safe_descriptor)


def _make_idempotency_key(
    file_hash,
    reference_fingerprint,
    config_fingerprint,
    password=None,
    *,
    investor_ref=None,
):
    # Use a process-local keyed fingerprint so neither the raw password nor a
    # reusable offline password hash is stored in the job key.
    password_fingerprint = (
        hmac.new(
            _PASSWORD_FINGERPRINT_KEY,
            password.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if isinstance(password, str) and password
        else None
    )
    payload = json.dumps(
        {
            "file_sha256": file_hash,
            "reference_sha256": reference_fingerprint,
            "processing_config_sha256": config_fingerprint,
            "password_fingerprint": password_fingerprint,
            **(
                {"investor_ref": investor_ref}
                if investor_ref is not None
                else {}
            ),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _processing_config_fingerprint(processing_config):
    try:
        payload = json.dumps(
            processing_config,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("processing_config must contain finite JSON values") from exc
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _public_job(job):
    database_status = DATABASE_JOB_STATUS.get(
        job["status"], job.get("database_status", job["status"])
    )
    return {
        key: job.get(key)
        for key in (
            "job_id",
            "report_id",
            "status",
            "attempts",
            "created_at",
            "started_at",
            "completed_at",
            "duration_seconds",
            "processing_counts",
        )
    } | {"database_status": database_status}


def _processing_counts(result):
    cas_data = result.get("cas_data", {}) if isinstance(result, dict) else {}
    schemes = cas_data.get("schemes", []) if isinstance(cas_data, dict) else []
    transaction_count = sum(
        len(scheme.get("transactions", []))
        for scheme in schemes
        if isinstance(scheme, dict)
        and isinstance(scheme.get("transactions", []), list)
    )
    matching = result.get("matching_result") or {}
    return {
        "holdings_processed": len(schemes),
        "transactions_processed": transaction_count,
        "matched_holdings": matching.get("matched_count", 0),
        "unmatched_holdings": matching.get("unmatched_count", 0),
    }


def _report_input(report):
    if not isinstance(report, dict):
        raise ValueError("Each report input must be a dictionary")

    filename = report.get("filename")
    pdf_path = report.get("pdf_path", report.get("path"))
    pdf_bytes = report.get("pdf_bytes", report.get("content"))
    password = report.get("password")

    if not isinstance(filename, str) or not filename.strip():
        if pdf_path is not None:
            filename = Path(pdf_path).name
        else:
            raise ValueError("Report filename is required")
    filename = sanitize_pdf_filename(filename)
    if filename is None:
        raise ValueError("A valid PDF filename is required")
    if password is not None and not isinstance(password, str):
        raise ValueError("Report password must be a string or null")
    if pdf_path is None and not isinstance(pdf_bytes, (bytes, bytearray)):
        raise ValueError("Report must provide pdf_path or PDF bytes")
    if pdf_path is not None and pdf_bytes is not None:
        raise ValueError("Report must provide either pdf_path or PDF bytes")
    max_size = get_max_pdf_upload_size_bytes()
    if pdf_bytes is not None and len(pdf_bytes) > max_size:
        raise PDFUploadTooLargeError("PDF exceeds the configured size limit")
    if pdf_path is not None:
        try:
            path_size = os.path.getsize(pdf_path)
        except OSError:
            # Let the normal PDF reader report missing/unreadable paths. This
            # also keeps injected processors usable without creating dummy files.
            path_size = None
        if path_size is not None and path_size > max_size:
            raise PDFUploadTooLargeError("PDF exceeds the configured size limit")

    return filename, pdf_path, pdf_bytes, password


@dataclass(frozen=True)
class ReportExceptionClassification:
    """Authoritative classification of one report-processing exception.

    ``code``/``message`` drive internal batch failure rows; ``direct_http_*``
    are the public status and detail for direct (nonpersistent) HTTP
    processing; ``batch_http_status`` overrides the status when the same
    code is surfaced as a persistent batch-row failure.
    """

    code: str
    message: str
    direct_http_status: int | None = None
    direct_http_detail: str | None = None
    batch_http_status: int | None = None
    exception_types: tuple[type, ...] = ()


_EXCEPTION_CLASSIFICATIONS: tuple[ReportExceptionClassification, ...] = (
    ReportExceptionClassification(
        "upload_too_large", "PDF exceeds the configured size limit",
        413, "Uploaded PDF exceeds the maximum allowed size",
        exception_types=(PDFUploadTooLargeError,),
    ),
    ReportExceptionClassification(
        "reference_data_error", "Arbitrage reference data is unavailable or invalid",
        503, "Fund reference data is unavailable or invalid",
        exception_types=(ReferenceDataError,),
    ),
    ReportExceptionClassification(
        "pdf_error", "This PDF requires a password",
        400, "This PDF is password-protected; provide its password",
        exception_types=(PDFPasswordRequiredError,),
    ),
    ReportExceptionClassification(
        "pdf_error", "The PDF password is incorrect",
        400, "The PDF password is incorrect",
        exception_types=(PDFPasswordIncorrectError,),
    ),
    ReportExceptionClassification(
        "ocr_required", "Scanned PDF content cannot be processed; OCR is required",
        400, "Scanned PDF content cannot be processed; OCR is required",
        exception_types=(PDFOCRRequiredError,),
    ),
    ReportExceptionClassification(
        "pdf_error", "The PDF is corrupted or cannot be read",
        400, "The PDF is corrupted or cannot be read",
        exception_types=(PDFReadError,),
    ),
    ReportExceptionClassification(
        "empty_pdf", "No readable CAS text was found in the PDF",
        400, "Could not extract text from PDF",
        batch_http_status=422,
        exception_types=(EmptyPDFTextError,),
    ),
    ReportExceptionClassification(
        "invalid_cas", "CAS data is invalid for financial analysis",
        422, "CAS data is invalid for fund matching",
        exception_types=(InvalidCASDataError,),
    ),
    ReportExceptionClassification(
        "matching_error", "Fund matching could not be completed",
        500, "Fund matching could not be completed",
        exception_types=(FundMatchingExecutionError,),
    ),
    ReportExceptionClassification(
        "invalid_report", "CAS report input is invalid or unsupported",
        400, "CAS document is invalid or unsupported",
        exception_types=(ValueError,),
    ),
    ReportExceptionClassification(
        "processing_error", "CAS report processing failed",
        500, "CAS processing could not be completed",
    ),
)

_DEFAULT_EXCEPTION_CLASSIFICATION = _EXCEPTION_CLASSIFICATIONS[-1]


def classify_report_exception(exc) -> ReportExceptionClassification:
    """Classify one processing exception into the shared outcome record.

    Order matters: reference-data and CAS-specific ``ValueError`` subclasses
    precede the generic ``ValueError`` row; the final row is the catch-all.
    """
    for row in _EXCEPTION_CLASSIFICATIONS[:-1]:
        if row.exception_types and isinstance(exc, row.exception_types):
            return row
    return _DEFAULT_EXCEPTION_CLASSIFICATION


def http_failure_for_code(code) -> tuple[int, str] | None:
    """Return the (status, representative public detail) for a failure code.

    Persistent batch rows reuse the same statuses as direct processing unless
    a classification declares a batch-specific status (for example the
    ``empty_pdf`` code surfaces as 422 on the persistent path). The returned
    detail is representative of the code; persistent-path responses publish a
    sanitized generic detail instead.
    """
    if not isinstance(code, str) or not code.strip():
        return None
    for row in _EXCEPTION_CLASSIFICATIONS:
        if row.code == code:
            status = row.batch_http_status or row.direct_http_status
            detail = row.direct_http_detail or (
                _DEFAULT_EXCEPTION_CLASSIFICATION.direct_http_detail
            )
            return status, detail
    return None


# Backwards-compatible internal alias for the shared classifier.
_error_details = classify_report_exception


def process_cas_batch(
    reports,
    reference_data=None,
    *,
    database_reference_provider: DatabaseReferenceProvider | None = None,
    job_store=None,
    processing_config=None,
    report_values_provider: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
):
    """Process ordered report inputs and return JSON-safe results and totals.

    Each report is a dictionary containing ``filename`` and either ``pdf_path``
    (or ``path``) or byte content under ``pdf_bytes`` (or ``content``). An
    optional ``password`` is passed only to PDF extraction. The caller owns path
    inputs; byte inputs are written to temporary files that this function removes.

    ``None`` reference data uses the matcher's sample CSV unless a database
    reference provider is supplied. Database provider errors are reported as
    reference-data failures and never trigger CSV fallback. Supplied records,
    including an explicitly empty list, are validated and indexed once for the
    entire nonempty batch. Jobs are tracked in a process-local store by default;
    callers may inject a persistent implementation of ``JobStorage``. When a
    persistent store needs report data for a new job, ``report_values_provider``
    receives the input report and its computed file hash and returns the
    ReportRepository fields, including an application-supplied opaque
    ``investor_ref``. This function does not derive investor identity. The
    supplied investor reference is part of persistent request identity; its
    production source remains an application/management decision.
    """
    if not isinstance(reports, (list, tuple)):
        raise ValueError("Reports must be a list or tuple")

    if job_store is None:
        # Persistent-style library usage (report metadata for durable jobs)
        # must never silently land on the process-local in-memory store.
        if report_values_provider is not None:
            raise ValueError(
                "Persistent report metadata requires an explicit job_store; "
                "the process-local in-memory store is not durable"
            )
        logger.info(
            "CAS batch is using process-local in-memory job tracking",
            extra={"event": "cas_batch_in_memory_job_store"},
        )
        job_store = DEFAULT_JOB_STORE
    if database_reference_provider is not None:
        if reference_data is not None:
            raise ValueError(
                "Supply database_reference_provider or reference_data, not both"
            )
        if not callable(getattr(database_reference_provider, "get_reference_data", None)):
            raise TypeError("database_reference_provider must provide get_reference_data")
        if not callable(
            getattr(database_reference_provider, "get_nav_on_or_before", None)
        ):
            raise TypeError(
                "database_reference_provider must provide get_nav_on_or_before"
            )
        provider_source = getattr(database_reference_provider, "source", None)
        if not isinstance(provider_source, str) or not provider_source.strip():
            raise ValueError("database_reference_provider must have a reference source")
    if report_values_provider is not None and not callable(report_values_provider):
        raise TypeError("report_values_provider must be callable")
    processing_config = (
        dict(DEFAULT_PROCESSING_CONFIG)
        if processing_config is None
        else processing_config
    )
    if not isinstance(processing_config, dict):
        raise ValueError("processing_config must be a dictionary")
    config_fingerprint = _processing_config_fingerprint(processing_config)

    started = time.perf_counter()
    results = []
    successful = 0
    failed = 0
    in_progress = 0
    duplicate_count = 0
    holdings_processed = 0

    reference_index = None
    reference_error = None
    if database_reference_provider is not None and reports:
        try:
            reference_data = database_reference_provider.get_reference_data()
        except Exception as exc:
            reference_error = exc
    elif reference_data is None and reports:
        try:
            reference_data = load_default_reference_data()
        except Exception as exc:
            reference_error = exc
    reference_fingerprint = _stable_fingerprint(
        reference_data if reference_data is not None else {
            "default_reference_data": "unavailable"
        },
        sort_records=True,
    )
    if reports:
        if reference_error is None:
            try:
                reference_index = build_reference_match_index(reference_data)
            except Exception as exc:
                reference_error = exc

    for index, report in enumerate(reports):
        filename = report.get("filename") if isinstance(report, dict) else None
        filename = redact_filename(filename) if isinstance(filename, str) else None
        temp_path = None
        job_started = time.perf_counter()
        counts = {
            "holdings_processed": 0,
            "transactions_processed": 0,
            "matched_holdings": 0,
            "unmatched_holdings": 0,
        }
        file_hash = _input_file_hash(report)
        try:
            report_values = None
            if report_values_provider is not None:
                report_values = report_values_provider(report, file_hash)
                if not isinstance(report_values, dict):
                    raise TypeError("report_values_provider must return a dictionary")
                if report_values.get("file_hash") != file_hash:
                    raise ValueError(
                        "report_values_provider file_hash must match the input PDF"
                    )
                investor_ref = validate_investor_ref(report_values.get("investor_ref"))
                report_values = {**report_values, "investor_ref": investor_ref}
            else:
                investor_ref = None
            idempotency_key = _make_idempotency_key(
                file_hash,
                reference_fingerprint,
                config_fingerprint,
                report.get("password") if isinstance(report, dict) else None,
                investor_ref=investor_ref,
            )
            if report_values_provider is None:
                # Preserve compatibility with existing custom/in-memory stores
                # implementing the original one-argument claim contract.
                job, disposition = job_store.claim(idempotency_key)
            else:
                job, disposition = job_store.claim(
                    idempotency_key,
                    report_values=report_values,
                )
        except Exception:
            failed += 1
            code, message = "job_store_error", "Job tracking is unavailable"
            results.append({
                "index": index,
                "filename": filename,
                "status": "failed",
                "result": None,
                "job": None,
                "error": {"code": code, "message": message},
            })
            continue

        if disposition == "completed":
            successful += 1
            duplicate_count += 1
            logger.info(
                "Completed CAS job reused",
                extra={"event": "cas_job_duplicate", "job_id": job["job_id"]},
            )
            cached_result = job.get("result")
            if isinstance(cached_result, dict):
                cached_result["filename"] = filename or cached_result.get("filename")
            results.append({
                "index": index,
                "filename": filename,
                "status": "success",
                "duplicate": True,
                "result": redact_result_for_response(cached_result),
                "job": _public_job(job),
                "error": None,
            })
            continue
        if disposition == "running":
            in_progress += 1
            logger.info(
                "Duplicate CAS job is already running",
                extra={"event": "cas_job_in_progress", "job_id": job["job_id"]},
            )
            results.append({
                "index": index,
                "filename": filename,
                "status": "in_progress",
                "duplicate": True,
                "result": None,
                "job": _public_job(job),
                "error": {
                    "code": "job_already_running",
                    "message": "An identical report is already being processed",
                },
            })
            continue
        if disposition == "not_claimable":
            failed += 1
            logger.error(
                "CAS job exists but cannot be claimed",
                extra={"event": "cas_job_not_claimable", "job_id": job.get("job_id")},
            )
            results.append({
                "index": index,
                "filename": filename,
                "status": "failed",
                "duplicate": True,
                "result": redact_result_for_response(job.get("result")),
                "job": _public_job(job),
                "error": {
                    "code": "job_not_claimable",
                    "message": "The existing job cannot be retried under its current result policy",
                },
            })
            continue
        if disposition != "claimed":
            failed += 1
            logger.error(
                "Job store returned an unsupported claim disposition",
                extra={"event": "cas_job_claim_rejected", "disposition": str(disposition)},
            )
            results.append({
                "index": index,
                "filename": filename,
                "status": "failed",
                "duplicate": False,
                "result": None,
                "job": _public_job(job) if isinstance(job, dict) else None,
                "error": {
                    "code": "job_claim_rejected",
                    "message": "Job tracking did not grant a processing claim",
                },
            })
            continue

        completing = False
        try:
            job = job_store.mark_running(job["job_id"])
            logger.info(
                "CAS report job started",
                extra={"event": "cas_job_started", "job_id": job["job_id"]},
            )
            if reference_error is not None:
                raise ReferenceDataError from reference_error

            filename, pdf_path, pdf_bytes, password = _report_input(report)
            filename = redact_filename(filename)
            if pdf_bytes is not None:
                with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as temp_file:
                    temp_file.write(pdf_bytes)
                    temp_path = temp_file.name
                source_path = temp_path
            else:
                source_path = pdf_path

            processor_options = {
                "password": password,
                "reference_index": reference_index,
            }
            if database_reference_provider is not None:
                processor_options.update({
                    "reference_nav_lookup": (
                        database_reference_provider.get_nav_on_or_before
                    ),
                    "reference_source": database_reference_provider.source.strip(),
                })
            result = process_cas_pdf(
                source_path,
                filename=filename,
                **processor_options,
            )
            counts = _processing_counts(result)
            holdings_processed += counts["holdings_processed"]
            duration = time.perf_counter() - job_started
            is_success = result["is_valid"]
            if is_success:
                completing = True
                job = job_store.complete(
                    job["job_id"], result, counts, duration
                )
                successful += 1
                persisted_result = job.get("result") if isinstance(job, dict) else None
                historical_changes = (
                    persisted_result.get("historical_changes")
                    if isinstance(persisted_result, dict)
                    else None
                )
                if isinstance(historical_changes, dict):
                    # Propagate only the public historical section. Keep the
                    # batch processing result shape and avoid copying persisted
                    # Result fields that may contain raw CAS identifiers.
                    result["historical_changes"] = historical_changes
                logger.info(
                    "CAS report job completed",
                    extra={
                        "event": "cas_job_completed",
                        "job_id": job["job_id"],
                        "duration_seconds": job["duration_seconds"],
                        **counts,
                    },
                )
            else:
                job = job_store.fail(
                    job["job_id"],
                    counts,
                    duration,
                    result=result,
                )
                failed += 1
                logger.error(
                    "CAS report job failed validation",
                    extra={
                        "event": "cas_job_failed",
                        "job_id": job["job_id"],
                        "duration_seconds": job["duration_seconds"],
                        "error_code": "invalid_cas",
                        **counts,
                    },
                )
            results.append({
                "index": index,
                "filename": filename,
                "status": "success" if is_success else "failed",
                "duplicate": False,
                "result": redact_result_for_response(result),
                "job": _public_job(job),
                "error": None if is_success else {
                    "code": "invalid_cas",
                    "message": "CAS validation failed; see result.errors",
                },
            })
        except Exception as exc:
            failed += 1
            classification = classify_report_exception(exc)
            code, message = classification.code, classification.message
            duration = time.perf_counter() - job_started
            terminal_payload = getattr(exc, "job_payload", None) if completing else None
            if isinstance(terminal_payload, dict):
                # Some durable stores record terminal persistence failure
                # before raising. Do not issue a second transition with the
                # default PROCESSING_FAILED classification.
                public_job = _public_job(terminal_payload)
            else:
                try:
                    job = job_store.fail(
                        job["job_id"],
                        counts,
                        duration,
                    )
                    public_job = _public_job(job)
                except Exception:
                    public_job = _public_job(job)
            logger.error(
                "CAS report job failed",
                extra={
                    "event": "cas_job_failed",
                    "job_id": job["job_id"],
                    "duration_seconds": round(duration, 6),
                    "error_code": code,
                    **counts,
                },
            )
            results.append({
                "index": index,
                "filename": filename,
                "status": "failed",
                "duplicate": False,
                "result": None,
                "job": public_job,
                "error": {"code": code, "message": message},
            })
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    logger.error(
                        "Temporary batch PDF cleanup failed",
                        extra={
                            "event": "temporary_batch_pdf_cleanup_failed",
                            "job_id": job.get("job_id"),
                        },
                    )

    summary = {
        "total_reports": len(reports),
        "successful_reports": successful,
        "failed_reports": failed,
        "in_progress_reports": in_progress,
        "duplicate_reports": duplicate_count,
        "total_holdings_processed": holdings_processed,
        "execution_duration_seconds": round(time.perf_counter() - started, 6),
    }
    batch_result = {"results": results, "summary": summary}
    # Round-trip at the response boundary so Decimal calculations remain exact
    # internally while callers receive a strict JSON-compatible structure.
    encoded_result = json.dumps(
        batch_result,
        allow_nan=False,
        default=_json_default,
    )
    return json.loads(encoded_result)

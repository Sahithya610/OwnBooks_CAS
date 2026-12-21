
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
import tempfile
import os
import logging
import time

from app.logging_config import configure_logging
from app.output.builder import build_cas_response
from app.output.schemas import CASResponseSchema
from app.extraction.pdf_reader import (
    PDFPasswordIncorrectError,
    PDFPasswordRequiredError,
    PDFOCRRequiredError,
    PDFReadError,
)
from app.services.fund_matcher import (
    InvalidCASDataError,
    ReferenceDataError,
)
from app.services.cas_processor import (
    EmptyPDFTextError,
    FundMatchingExecutionError,
    process_cas_pdf,
)
from app.services.fund_matcher import (
    build_reference_match_index,
    load_default_reference_data,
)
from app.scheduler import SchedulerConfig
from app.upload_security import (
    MULTIPART_OVERHEAD_ALLOWANCE_BYTES,
    UPLOAD_READ_CHUNK_BYTES,
    UploadRequestSizeLimitMiddleware,
    get_max_pdf_upload_size_bytes,
    has_pdf_header,
    sanitize_pdf_filename,
)

configure_logging()
logger = logging.getLogger(__name__)
app = FastAPI(title="OwnBooks CAS Microservice")
app.state.cas_scheduler = None
app.state.max_pdf_upload_size_bytes = get_max_pdf_upload_size_bytes()
app.add_middleware(
    UploadRequestSizeLimitMiddleware,
    max_request_bytes=(
        app.state.max_pdf_upload_size_bytes + MULTIPART_OVERHEAD_ALLOWANCE_BYTES
    ),
)


def _raise_logged_http_error(
    status_code, detail, processing_started, *, error_code=None
):
    log_fields = {
        "event": "cas_processing_failed",
        "duration_seconds": round(time.perf_counter() - processing_started, 6),
        "http_status": status_code,
    }
    if error_code:
        log_fields["error_code"] = error_code
    logger.error(
        "CAS upload processing failed",
        extra=log_fields,
    )
    raise HTTPException(status_code=status_code, detail=detail)


@app.get("/")
def home():
    return {"message": "OwnBooks CAS Microservice is running"}


@app.get("/health")
def health():
    """Application liveness check; does not probe downstream dependencies."""
    return {"status": "alive"}


@app.exception_handler(RequestValidationError)
async def sanitized_request_validation_error(request, exc):
    return JSONResponse(status_code=422, content={"detail": "Invalid request"})


@app.exception_handler(Exception)
async def sanitized_internal_error(request, exc):
    logger.error(
        "Unhandled request failure",
        extra={"event": "request_failed", "http_status": 500},
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "The request could not be processed"},
    )


def _scheduler_readiness():
    scheduler = getattr(app.state, "cas_scheduler", None)
    if scheduler is not None:
        config = getattr(scheduler, "config", None)
        if config is not None and not config.enabled:
            return "disabled", True
        try:
            if scheduler.running:
                return "running", True
        except Exception:
            return "unavailable", False
        return "not_running", False

    try:
        configured = SchedulerConfig.from_environment()
    except (TypeError, ValueError):
        return "misconfigured", False
    if configured.enabled:
        return "not_started", False
    return "disabled", True


@app.get("/ready")
def ready():
    """Dependency readiness check; the unused database is intentionally omitted."""
    checks = {}
    is_ready = True

    try:
        reference_data = load_default_reference_data()
        build_reference_match_index(reference_data)
        checks["reference_data"] = "available"
    except Exception:
        checks["reference_data"] = "unavailable"
        is_ready = False
        logger.error(
            "A required readiness dependency is unavailable",
            extra={"event": "readiness_dependency_unavailable", "dependency": "reference_data"},
        )

    scheduler_status, scheduler_ready = _scheduler_readiness()
    checks["scheduler"] = scheduler_status
    if not scheduler_ready:
        is_ready = False
        logger.error(
            "A configured scheduler is not ready",
            extra={"event": "readiness_dependency_unavailable", "dependency": "scheduler"},
        )

    if not is_ready:
        raise HTTPException(
            status_code=503,
            detail={"status": "not_ready", "checks": checks},
        )
    return {"status": "ready", "checks": checks}


@app.post("/reports/upload")
async def upload_cas(file: UploadFile = File(...), password: str | None = Form(default=None)):

    safe_filename = sanitize_pdf_filename(file.filename)
    if safe_filename is None:
        raise HTTPException(
            status_code=400,
            detail="A valid PDF filename is required",
        )

    temp_path = None
    processing_started = time.perf_counter()
    logger.info(
        "CAS upload processing started",
        extra={"event": "cas_processing_started"},
    )

    try:
        max_upload_size = getattr(
            app.state,
            "max_pdf_upload_size_bytes",
            get_max_pdf_upload_size_bytes(),
        )
        total_bytes = 0
        prefix = bytearray()
        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=".pdf"
        ) as temp_file:
            temp_path = temp_file.name
            while True:
                chunk = await file.read(UPLOAD_READ_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_upload_size:
                    raise HTTPException(
                        status_code=413,
                        detail="Uploaded PDF exceeds the maximum allowed size",
                    )
                if len(prefix) < 1024:
                    prefix.extend(chunk[: 1024 - len(prefix)])
                temp_file.write(chunk)

        if total_bytes == 0:
            raise HTTPException(status_code=400, detail="Uploaded file is empty")
        if not has_pdf_header(prefix):
            raise HTTPException(status_code=400, detail="Uploaded file is not a valid PDF")

        result = process_cas_pdf(
            temp_path,
            filename=safe_filename,
            password=password,
        )
        matching = result.get("matching_result") or {}
        logger.info(
            "CAS upload processing completed",
            extra={
                "event": "cas_processing_completed",
                "duration_seconds": round(time.perf_counter() - processing_started, 6),
                "status": "valid" if result["is_valid"] else "invalid",
                "holdings_processed": len(result["cas_data"].get("schemes", [])),
                "transactions_processed": sum(
                    len(scheme.get("transactions", []))
                    for scheme in result["cas_data"].get("schemes", [])
                ),
                "matched_holdings": matching.get("matched_count", 0),
                "unmatched_holdings": matching.get("unmatched_count", 0),
            },
        )
        return result

    except PDFPasswordRequiredError:
        _raise_logged_http_error(
            400, "This PDF is password-protected; provide its password", processing_started
        )
    except PDFPasswordIncorrectError:
        _raise_logged_http_error(400, "The PDF password is incorrect", processing_started)
    except PDFOCRRequiredError:
        _raise_logged_http_error(
            400, "Scanned PDF content cannot be processed; OCR is required", processing_started
        )
    except PDFReadError:
        _raise_logged_http_error(
            400, "The PDF is corrupted or cannot be read", processing_started
        )
    except EmptyPDFTextError:
        _raise_logged_http_error(400, "Could not extract text from PDF", processing_started)
    except ReferenceDataError:
        _raise_logged_http_error(
            503, "Fund reference data is unavailable or invalid", processing_started
        )
    except InvalidCASDataError:
        _raise_logged_http_error(
            422, "CAS data is invalid for fund matching", processing_started
        )
    except FundMatchingExecutionError:
        _raise_logged_http_error(
            500, "Fund matching could not be completed", processing_started
        )
    except ValueError:
        _raise_logged_http_error(
            400, "CAS document is invalid or unsupported", processing_started
        )
    except HTTPException as exc:
        allowed_details = {
            "A valid PDF filename is required",
            "Uploaded file is empty",
            "Uploaded file is not a valid PDF",
            "Uploaded PDF exceeds the maximum allowed size",
        }
        safe_detail = (
            exc.detail
            if exc.status_code in {400, 413}
            and isinstance(exc.detail, str)
            and exc.detail in allowed_details
            else "The request could not be processed"
        )
        _raise_logged_http_error(
            exc.status_code,
            safe_detail,
            processing_started,
        )
    except Exception as exc:
        _raise_logged_http_error(
            500,
            "CAS processing could not be completed",
            processing_started,
            error_code=type(exc).__name__,
        )

    finally:
        # 8. Delete temporary PDF
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                logger.error(
                    "Temporary upload cleanup failed",
                    extra={"event": "temporary_upload_cleanup_failed"},
                )
        try:
            await file.close()
        except Exception:
            logger.error(
                "Uploaded file cleanup failed",
                extra={"event": "uploaded_file_cleanup_failed"},
            )


@app.post("/v2/reports/upload", response_model=CASResponseSchema)
async def upload_cas_standardized(
    file: UploadFile = File(...),
    password: str | None = Form(default=None),
):
    """Return the standardized v2 envelope while retaining the v1 route."""
    processing_result = await upload_cas(file=file, password=password)
    return build_cas_response(processing_result)

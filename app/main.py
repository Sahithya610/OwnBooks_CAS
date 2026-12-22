
from fastapi import Depends, FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
import os
import tempfile
import logging
from typing import Awaitable, Callable

from app.logging_config import configure_logging
from app.config import settings
from app.arbitrage.provider import DatabaseArbitrageReferenceProvider
from app.output.builder import build_cas_response
from app.output.schemas import CASResponseSchema
from app.services.application_service import (
    CASApplicationService,
    create_reference_provider,
)
from app.services.batch_processor import process_cas_batch
from app.services.cas_processor import process_cas_pdf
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


TrustedInvestorRefProvider = Callable[
    [Request], str | None | Awaitable[str | None]
]
DatabaseJobStoreFactory = Callable[[], object]


def get_reference_provider() -> DatabaseArbitrageReferenceProvider | None:
    """Build the configured provider without opening a database session."""
    source = settings.ARBITRAGE_REFERENCE_SOURCE
    if source is None:
        return None
    try:
        session_factory = get_reference_session_factory()
        return DatabaseArbitrageReferenceProvider(session_factory, source=source)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Fund reference data is unavailable or invalid",
        ) from exc


def get_reference_session_factory():
    """Resolve SessionLocal lazily so CSV-only deployments need no DB config."""
    from app.db.session import SessionLocal

    return SessionLocal


def get_trusted_investor_ref_provider() -> TrustedInvestorRefProvider | None:
    """Return the application's trusted identity integration, when installed.

    Authentication/account identity is intentionally supplied by the host
    application. This service does not derive it from CAS document contents.
    """
    return None


def create_database_job_store():
    """Build a store around the session factory, never a shared Session."""
    from app.db.session import SessionLocal
    from app.services.database_job_store import DatabaseJobStore

    return DatabaseJobStore(SessionLocal)


def get_database_job_store_factory() -> DatabaseJobStoreFactory:
    """Expose a replaceable, lazy database job-store factory dependency."""
    return create_database_job_store


def _application_service(
    job_store_factory: DatabaseJobStoreFactory,
    investor_ref_provider: TrustedInvestorRefProvider | None,
) -> CASApplicationService:
    """Build the orchestration service from current module-level wiring.

    Runners and settings are resolved at request time so existing dependency
    overrides and module patches keep steering application behaviour.
    """
    return CASApplicationService(
        settings=settings,
        batch_runner=process_cas_batch,
        processor=process_cas_pdf,
        job_store_factory=job_store_factory,
        reference_provider_factory=create_reference_provider,
        investor_ref_resolver=investor_ref_provider,
    )


async def _store_upload_temporarily(
    file: UploadFile, max_upload_size: int, temp_path: str
) -> tuple[int, bytearray]:
    """Stream one upload into an already-created temporary file with enforced limits.

    The caller creates the temp file and owns cleanup so it is always deleted
    regardless of which error (size-limit, empty, bad header) terminates
    streaming.
    """
    total_bytes = 0
    prefix = bytearray()
    with open(temp_path, "wb") as temp_file:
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
    return total_bytes, prefix


def _http_exception_from_outcome(outcome) -> HTTPException:
    return HTTPException(
        status_code=outcome.status_code if outcome.status_code else 500,
        detail=outcome.detail,
    )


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
def ready(
    reference_provider: DatabaseArbitrageReferenceProvider | None = Depends(
        get_reference_provider
    ),
):
    """Check the configured reference source and scheduler readiness."""
    checks = {}
    is_ready = True

    try:
        reference_data = (
            reference_provider.get_reference_data()
            if reference_provider is not None
            else load_default_reference_data()
        )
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


def _sanitize_transport_http_exception(exc: HTTPException) -> HTTPException:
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
    return HTTPException(status_code=exc.status_code, detail=safe_detail)


async def _process_upload_request(
    *,
    request: Request,
    file: UploadFile,
    password: str | None,
    reference_provider: DatabaseArbitrageReferenceProvider | None,
    investor_ref_provider: TrustedInvestorRefProvider | None,
    job_store_factory: DatabaseJobStoreFactory,
):
    """Shared transport flow: stream, delegate to the service, translate.

    Returns the privacy-safe v1 payload, or raises the mapped HTTPException.
    """
    safe_filename = sanitize_pdf_filename(file.filename)
    if safe_filename is None:
        raise HTTPException(
            status_code=400,
            detail="A valid PDF filename is required",
        )

    temp_path = None
    logger.info(
        "CAS upload processing started",
        extra={"event": "cas_processing_started"},
    )

    # Pre-create the temp file so the finally block can always delete it,
    # even if streaming raises an HTTPException mid-stream.
    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as _tf:
        temp_path = _tf.name

    try:
        max_upload_size = getattr(
            app.state,
            "max_pdf_upload_size_bytes",
            get_max_pdf_upload_size_bytes(),
        )
        await _store_upload_temporarily(file, max_upload_size, temp_path)
        service = _application_service(job_store_factory, investor_ref_provider)
        outcome = await service.process_upload(
            pdf_path=temp_path,
            filename=safe_filename,
            password=password,
            request=request,
            reference_provider=reference_provider,
        )
    except HTTPException as exc:
        logger.error(
            "CAS upload processing failed",
            extra={"event": "cas_processing_failed", "http_status": exc.status_code},
        )
        raise _sanitize_transport_http_exception(exc) from exc
    finally:
        # Delete temporary PDF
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

    if outcome is None or not outcome.succeeded:
        raise _http_exception_from_outcome(outcome)
    return outcome.result


@app.post("/reports/upload")
async def upload_cas(
    request: Request,
    file: UploadFile = File(...),
    password: str | None = Form(default=None),
    reference_provider: DatabaseArbitrageReferenceProvider | None = Depends(
        get_reference_provider
    ),
    investor_ref_provider: TrustedInvestorRefProvider | None = Depends(
        get_trusted_investor_ref_provider
    ),
    job_store_factory: DatabaseJobStoreFactory = Depends(
        get_database_job_store_factory
    ),
):
    return await _process_upload_request(
        request=request,
        file=file,
        password=password,
        reference_provider=reference_provider,
        investor_ref_provider=investor_ref_provider,
        job_store_factory=job_store_factory,
    )


@app.post("/v2/reports/upload", response_model=CASResponseSchema)
async def upload_cas_standardized(
    request: Request,
    file: UploadFile = File(...),
    password: str | None = Form(default=None),
    reference_provider: DatabaseArbitrageReferenceProvider | None = Depends(
        get_reference_provider
    ),
    investor_ref_provider: TrustedInvestorRefProvider | None = Depends(
        get_trusted_investor_ref_provider
    ),
    job_store_factory: DatabaseJobStoreFactory = Depends(
        get_database_job_store_factory
    ),
):
    """Return the standardized v2 envelope using the application service."""
    processing_result = await _process_upload_request(
        request=request,
        file=file,
        password=password,
        reference_provider=reference_provider,
        investor_ref_provider=investor_ref_provider,
        job_store_factory=job_store_factory,
    )
    return build_cas_response(processing_result)

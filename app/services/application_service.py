"""Application-level orchestration for CAS upload processing.

``CASApplicationService`` sits between the FastAPI routes and the existing
business services. It owns upload-mode selection, trusted investor identity
resolution, persistent job-store construction, reference/NAV provider wiring,
batch and direct processor invocation, typed outcome mapping, and the final
privacy-safe result hand-off. It never imports transport concerns (FastAPI)
and never imports from ``app.main``.

Persisted-result redaction stays inside ``DatabaseJobStore``; this service
applies the response-boundary redaction only where a raw processor result is
returned directly (nonpersistent uploads). Persistent results are already
redacted at persistence and duplicate-reuse boundaries, so they are returned
without a second redaction pass.
"""

import inspect
import logging
import time
from dataclasses import dataclass
from functools import partial
from typing import Any, Awaitable, Callable

from anyio import to_thread

from app.arbitrage.reference_errors import ReferenceNAVConflictError
from app.config import settings as _default_app_settings
from app.output.builder import build_cas_response  # re-exported for callers
from app.output.schemas import CASResponseSchema
from app.privacy import redact_result_for_response, validate_investor_ref
from app.services.batch_processor import (
    classify_report_exception,
    http_failure_for_code,
    process_cas_batch,
)
from app.services.cas_processor import process_cas_pdf
from app.services.fund_matcher import ReferenceDataError


logger = logging.getLogger(__name__)

# Sentinel distinguishing "dependency not supplied" (use the documented
# default) from an explicitly supplied invalid value such as ``None``.
_UNSET = object()

TrustedInvestorRefResolver = Callable[[Any], "str | None | Awaitable[str | None]"]
JobStoreFactory = Callable[[], Any]
ReferenceProviderFactory = Callable[[], Any]

_GENERIC_FAILURE_DETAIL = "The request could not be processed"


class TrustedIdentityUnavailableError(RuntimeError):
    """Raised when trusted investor identity is absent or unusable."""


class PersistentProcessingUnavailableError(RuntimeError):
    """Raised when persistent job tracking cannot be created or executed."""


class ReferenceProviderUnavailableError(RuntimeError):
    """Raised when the configured database reference provider cannot load."""


@dataclass(frozen=True)
class ApplicationUploadOutcome:
    """One typed application outcome for a CAS upload request.

    ``result`` carries the privacy-safe payload for successful processing.
    Failed outcomes carry the public HTTP status, a safe detail string, and a
    stable internal ``error_code`` for logging and tests.
    """

    result: dict[str, Any] | None
    status_code: int | None = None
    detail: str | None = None
    error_code: str | None = None
    duration_seconds: float = 0.0
    processing_id: str | None = None
    report_id: str | None = None
    processing_date: str | None = None
    investor_ref: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.result is not None


# ---------------------------------------------------------------------------
# Single outcome-mapping tables
# ---------------------------------------------------------------------------

# Persistent batch-row failure details are intentionally sanitized to the
# generic public body; statuses come from the shared classifier by code.
_BATCH_DUPLICATE_RUNNING_DETAIL = _GENERIC_FAILURE_DETAIL
_BATCH_DUPLICATE_NOT_CLAIMABLE_DETAIL = _GENERIC_FAILURE_DETAIL
_BATCH_STRUCTURE_FAILURE = (503, _GENERIC_FAILURE_DETAIL)
_BATCH_ROW_DEFAULT_FAILURE_STATUS = 500
_BATCH_ROW_JOB_STORE_FAILURE_STATUS = 503


def create_database_job_store():
    """Build a store around the session factory, never a shared Session."""
    from app.db.session import SessionLocal
    from app.services.database_job_store import DatabaseJobStore

    return DatabaseJobStore(SessionLocal)


def create_reference_provider():
    """Build the configured NAV provider without opening a database session."""
    source = _default_app_settings.ARBITRAGE_REFERENCE_SOURCE
    if source is None:
        return None
    try:
        from app.arbitrage.provider import DatabaseArbitrageReferenceProvider
        from app.db.session import SessionLocal

        return DatabaseArbitrageReferenceProvider(SessionLocal, source=source)
    except Exception as exc:
        raise ReferenceProviderUnavailableError from exc


def batch_outcome_failure(row: dict[str, Any]) -> tuple[int, str, str | None]:
    """Map one failed batch row to (HTTP status, public detail, error code)."""
    error = row.get("error") if isinstance(row.get("error"), dict) else {}
    code = error.get("code")
    status = row.get("status")

    if status == "in_progress" or code in {"job_already_running"}:
        return 409, _BATCH_DUPLICATE_RUNNING_DETAIL, "job_already_running"
    if code in {"job_not_claimable", "job_claim_rejected"}:
        return 409, _BATCH_DUPLICATE_NOT_CLAIMABLE_DETAIL, code
    if code == "job_store_error":
        return _BATCH_ROW_JOB_STORE_FAILURE_STATUS, _GENERIC_FAILURE_DETAIL, code
    mapped = http_failure_for_code(code)
    if mapped is not None:
        return mapped[0], _GENERIC_FAILURE_DETAIL, code
    return _BATCH_ROW_DEFAULT_FAILURE_STATUS, _GENERIC_FAILURE_DETAIL, code


def direct_exception_failure(exc: Exception) -> tuple[int, str]:
    """Map one processor exception to (HTTP status, public detail).

    Delegates entirely to the shared classifier in the batch processor so a
    single authoritative table drives both direct and batch failure outcomes.
    """
    classification = classify_report_exception(exc)
    return classification.direct_http_status, classification.direct_http_detail


class CASApplicationService:
    """Coordinate one CAS upload end to end without transport concerns."""

    def __init__(
        self,
        *,
        settings: Any = _UNSET,
        batch_runner: Callable[..., Any] = _UNSET,
        processor: Callable[..., Any] = _UNSET,
        job_store_factory: JobStoreFactory = _UNSET,
        reference_provider_factory: ReferenceProviderFactory = _UNSET,
        investor_ref_resolver: TrustedInvestorRefResolver | None = None,
        redactor: Callable[[Any], Any] = _UNSET,
    ):
        # Settings follow the same contract as the callable dependencies: an
        # omitted argument selects the application settings singleton, while
        # an explicitly supplied ``None`` is rejected because a settings
        # object is required to choose the upload mode.
        self._settings = (
            _default_app_settings if settings is _UNSET else settings
        )
        if self._settings is None:
            raise ValueError("A settings object is required")
        # An omitted dependency selects its documented default; an explicitly
        # supplied value is validated uniformly, including explicit ``None``.
        self._batch_runner = (
            process_cas_batch if batch_runner is _UNSET else batch_runner
        )
        self._processor = (
            process_cas_pdf if processor is _UNSET else processor
        )
        self._job_store_factory = (
            create_database_job_store
            if job_store_factory is _UNSET
            else job_store_factory
        )
        self._reference_provider_factory = (
            create_reference_provider
            if reference_provider_factory is _UNSET
            else reference_provider_factory
        )
        self._investor_ref_resolver = investor_ref_resolver
        self._redactor = (
            redact_result_for_response if redactor is _UNSET else redactor
        )

        if not callable(self._batch_runner):
            raise TypeError("batch_runner must be callable")
        if not callable(self._processor):
            raise TypeError("processor must be callable")
        if not callable(self._job_store_factory):
            raise TypeError("job_store_factory must be callable")
        if not callable(self._reference_provider_factory):
            raise TypeError("reference_provider_factory must be callable")
        if self._investor_ref_resolver is not None and not callable(
            self._investor_ref_resolver
        ):
            raise TypeError("investor_ref_resolver must be callable or null")
        if not callable(self._redactor):
            raise TypeError("redactor must be callable")

    # ------------------------------------------------------------------
    # Public use case
    # ------------------------------------------------------------------

    async def process_upload(
        self,
        *,
        pdf_path: str,
        filename: str,
        password: str | None = None,
        request: Any = None,
        reference_provider: Any = None,
    ) -> ApplicationUploadOutcome:
        """Process one uploaded CAS PDF and return a typed outcome."""
        started = time.perf_counter()
        try:
            if self._settings.PERSISTENT_UPLOADS_ENABLED:
                outcome = await self._process_persistent(
                    pdf_path=pdf_path,
                    filename=filename,
                    password=password,
                    request=request,
                    reference_provider=reference_provider,
                    started=started,
                )
            else:
                process = partial(
                    self._process_direct,
                    pdf_path=pdf_path,
                    filename=filename,
                    password=password,
                    reference_provider=reference_provider,
                    started=started,
                )
                outcome = await to_thread.run_sync(process)
        except TrustedIdentityUnavailableError:
            outcome = self._failure(
                503, _GENERIC_FAILURE_DETAIL, "identity_unavailable", started
            )
        except PersistentProcessingUnavailableError:
            outcome = self._failure(
                503, _GENERIC_FAILURE_DETAIL, "persistent_processing_unavailable", started
            )
        except ReferenceProviderUnavailableError:
            outcome = self._failure(
                503,
                "Fund reference data is unavailable or invalid",
                "reference_provider_unavailable",
                started,
            )
        except Exception as exc:
            status_code, detail = direct_exception_failure(exc)
            error_code = type(exc).__name__ if status_code == 500 else None
            outcome = self._failure(status_code, detail, error_code, started)

        if outcome.succeeded:
            self._log_completed(outcome.result, outcome.duration_seconds)
        else:
            self._log_failed(outcome)
        return outcome

    # ------------------------------------------------------------------
    # Persistent orchestration
    # ------------------------------------------------------------------

    async def _process_persistent(
        self,
        *,
        pdf_path: str,
        filename: str,
        password: str | None,
        request: Any,
        reference_provider: Any,
        started: float,
    ) -> ApplicationUploadOutcome:
        # Identity must be resolved and validated before any job store is
        # created, preserving the existing fail-closed ordering.
        investor_ref = await self._resolve_investor_ref(request)

        try:
            job_store = self._job_store_factory()
        except Exception as exc:
            raise PersistentProcessingUnavailableError from exc

        def report_values_provider(report, file_hash):
            return {
                "filename": filename,
                "file_hash": file_hash,
                "investor_ref": investor_ref,
            }

        try:
            run_batch = partial(
                self._batch_runner,
                [{
                    "filename": filename,
                    "pdf_path": pdf_path,
                    "password": password,
                }],
                database_reference_provider=reference_provider,
                job_store=job_store,
                report_values_provider=report_values_provider,
            )
            batch_result = await to_thread.run_sync(run_batch)
        except Exception as exc:
            raise PersistentProcessingUnavailableError from exc

        return self._outcome_from_batch(batch_result, started=started, investor_ref=investor_ref)

    async def _resolve_investor_ref(self, request: Any) -> str:
        resolver = self._investor_ref_resolver
        if resolver is None:
            raise TrustedIdentityUnavailableError
        try:
            investor_ref = resolver(request)
            if inspect.isawaitable(investor_ref):
                investor_ref = await investor_ref
        except Exception as exc:
            raise TrustedIdentityUnavailableError from exc

        try:
            return validate_investor_ref(investor_ref)
        except ValueError:
            raise TrustedIdentityUnavailableError from None

    def _outcome_from_batch(
        self, batch_result: Any, *, started: float, investor_ref: str
    ) -> ApplicationUploadOutcome:
        rows = batch_result.get("results") if isinstance(batch_result, dict) else None
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            return self._failure(
                _BATCH_STRUCTURE_FAILURE[0],
                _BATCH_STRUCTURE_FAILURE[1],
                "persistent_batch_unavailable",
                started,
            )

        row = rows[0]
        if row.get("status") == "success":
            result = row.get("result")
            if isinstance(result, dict):
                # Only the trusted resolver and job store supply response metadata.
                job = row.get("job") or {}
                return ApplicationUploadOutcome(
                    result=result,
                    processing_id=job.get("job_id"),
                    report_id=job.get("report_id"),
                    processing_date=job.get("completed_at"),
                    investor_ref=investor_ref,
                    duration_seconds=time.perf_counter() - started,
                )
            return self._failure(
                503,
                _GENERIC_FAILURE_DETAIL,
                "persistent_result_missing",
                started,
            )

        status_code, detail, code = batch_outcome_failure(row)
        return self._failure(status_code, detail, code, started)

    # ------------------------------------------------------------------
    # Nonpersistent orchestration
    # ------------------------------------------------------------------

    def _process_direct(
        self,
        *,
        pdf_path: str,
        filename: str,
        password: str | None,
        reference_provider: Any,
        started: float,
    ) -> ApplicationUploadOutcome:
        provider = (
            reference_provider
            if reference_provider is not None
            else self._configured_reference_provider()
        )
        if provider is None:
            result = self._processor(
                pdf_path,
                filename=filename,
                password=password,
            )
        else:
            reference_data = self._load_reference_rows(provider)
            result = self._processor(
                pdf_path,
                filename=filename,
                password=password,
                reference_data=reference_data,
                reference_nav_lookup=self._nav_lookup(provider),
                reference_source=provider.source,
            )
        redacted = self._redactor(result)
        if not isinstance(redacted, dict):
            return self._failure(
                500,
                "CAS processing could not be completed",
                "processing_result_missing",
                started,
            )
        return ApplicationUploadOutcome(
            result=redacted,
            duration_seconds=time.perf_counter() - started,
        )

    def _configured_reference_provider(self) -> Any:
        """Invoke the provider factory, mapping construction failures to 503."""
        try:
            return self._reference_provider_factory()
        except Exception as exc:
            raise ReferenceProviderUnavailableError from exc

    @staticmethod
    def _load_reference_rows(provider: Any) -> list[dict[str, Any]]:
        """Load configured rows while keeping backend details out of results."""
        try:
            rows = provider.get_reference_data()
            # None tells the processor to load the sample CSV. A configured
            # provider must explicitly return its own rows, even when empty.
            if not isinstance(rows, (list, tuple)):
                raise ReferenceDataError("Invalid reference data response")
            return rows
        except ReferenceDataError:
            raise
        except Exception as exc:
            raise ReferenceDataError(
                "Database reference data is unavailable"
            ) from exc

    @staticmethod
    def _nav_lookup(provider: Any) -> Callable[[str, Any, str | None], Any]:
        """Wrap backend failures while preserving source-conflict semantics."""

        def lookup(isin, statement_date, source):
            try:
                return provider.get_nav_on_or_before(isin, statement_date, source)
            except (ReferenceDataError, ReferenceNAVConflictError):
                raise
            except Exception as exc:
                raise ReferenceDataError(
                    "Database reference data is unavailable"
                ) from exc

        return lookup

    # ------------------------------------------------------------------
    # Outcome helpers
    # ------------------------------------------------------------------

    def _failure(
        self, status_code: int, detail: str, error_code: str | None, started: float
    ) -> ApplicationUploadOutcome:
        return ApplicationUploadOutcome(
            result=None,
            status_code=status_code,
            detail=detail,
            error_code=error_code,
            duration_seconds=time.perf_counter() - started,
        )

    @staticmethod
    def _log_completed(result: dict[str, Any], duration_seconds: float) -> None:
        matching = result.get("matching_result") or {}
        cas_data = result.get("cas_data") or {}
        schemes = cas_data.get("schemes", []) if isinstance(cas_data, dict) else []
        logger.info(
            "CAS upload processing completed",
            extra={
                "event": "cas_processing_completed",
                "duration_seconds": round(duration_seconds, 6),
                "status": "valid" if result.get("is_valid") else "invalid",
                "holdings_processed": len(schemes) if isinstance(schemes, list) else 0,
                "transactions_processed": (
                    sum(
                        len(scheme.get("transactions", []))
                        for scheme in schemes
                        if isinstance(scheme, dict)
                    )
                    if isinstance(schemes, list)
                    else 0
                ),
                "matched_holdings": matching.get("matched_count", 0),
                "unmatched_holdings": matching.get("unmatched_count", 0),
            },
        )

    @staticmethod
    def _log_failed(outcome: ApplicationUploadOutcome) -> None:
        log_fields = {
            "event": "cas_processing_failed",
            "duration_seconds": round(outcome.duration_seconds, 6),
            "http_status": outcome.status_code,
        }
        if outcome.error_code:
            log_fields["error_code"] = outcome.error_code
        logger.error("CAS upload processing failed", extra=log_fields)


__all__ = [
    "ApplicationUploadOutcome",
    "CASApplicationService",
    "PersistentProcessingUnavailableError",
    "ReferenceProviderUnavailableError",
    "TrustedIdentityUnavailableError",
    "batch_outcome_failure",
    "build_cas_response",
    "CASResponseSchema",
    "create_database_job_store",
    "create_reference_provider",
    "direct_exception_failure",
]

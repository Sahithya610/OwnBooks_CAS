"""Orchestrate one registered website attempt including durable scheduled retry decisions."""

import asyncio
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import ValidationError

from app.scraping.adapters.base import ExtractionResult, NAVBatch, NAVProvider
from app.scraping.adapters.mfnav import MFNAVProvider, MFNAVValidationError
from app.scraping.adapters.registry import AdapterNotFoundError, AdapterRegistry
from app.scraping.fetcher import (
    FetchConnectionError,
    FetchStatusError,
    FetchTimeoutError,
    HTTPFetcher,
    ResponseTooLargeError,
    UnsafeURLError,
    UnsupportedContentTypeError,
)
from app.scraping.html_parser import HTMLParser
from app.scraping.models import ScrapeTarget
from app.scraping.monitoring import RecoveryEvent, execution, worker_label
from app.scraping.persistence import CommitOutcomeUnknown, RunStateError, ScrapePersistence
from app.scraping.rate_limiter import RequestDeferred
from app.scraping.retry_policy import Category, classify, interruption
from app.scraping.scheduler_guard import OwnershipLost, SchedulerOwnershipGuard


@dataclass(frozen=True, slots=True)
class RunResult:
    """Completion reported by persistence, including an empty extraction failure."""

    run_id: UUID
    status: Literal["SUCCESS", "FAILED", "SKIPPED", "PENDING"]
    response_code: int | None
    observation_count: int


class ScrapeWorkerError(Exception):
    """A run failed. The original exception is chained for the caller."""

    def __init__(self, run_id: UUID, message: str, response_code: int | None):
        super().__init__(message)
        self.run_id = run_id
        self.response_code = response_code


def _failure_message(exc: Exception, fallback: str) -> str:
    """Keep URLs, source text, validation inputs and SQL out of stored errors."""
    if isinstance(exc, RequestDeferred):
        return "Request deferred by provider cooldown"
    if isinstance(exc, FetchStatusError):
        return f"Website returned HTTP {exc.status_code}"
    if isinstance(exc, FetchTimeoutError):
        return "Website fetch timed out"
    if isinstance(exc, FetchConnectionError):
        return "Website connection failed"
    if isinstance(exc, UnsafeURLError):
        return "Website URL or redirect rejected by safety policy"
    if isinstance(exc, UnsupportedContentTypeError):
        return "Unsupported website content type or encoding"
    if isinstance(exc, ResponseTooLargeError):
        return "Website response exceeded the size limit"
    if isinstance(exc, AdapterNotFoundError):
        return "No adapter registered for this website"
    if isinstance(exc, MFNAVValidationError):
        return str(exc)
    if isinstance(exc, ValidationError):
        return "Invalid extracted observation data"
    return fallback


def _validated_batch(rows: list[ExtractionResult]) -> list[ExtractionResult]:
    """Enforce the adapter contract, including instances built without validation."""
    if not isinstance(rows, list):
        raise TypeError("Adapter must return a list of observations")
    validated = []
    for row in rows:
        if not isinstance(row, ExtractionResult):
            raise TypeError("Expected an ExtractionResult")
        # Validating an existing Pydantic instance can skip its field validators.
        validated.append(ExtractionResult.model_validate(vars(row)))
    return validated


class ScrapeWorker:
    """Execute one attempt using caller-provided components and a registered target."""

    def __init__(
        self,
        fetcher: HTTPFetcher,
        registry: AdapterRegistry,
        persistence: ScrapePersistence,
        *, worker_id: str | None = None, heartbeat_seconds: float = 30,
    ) -> None:
        self._fetcher = fetcher
        self._registry = registry
        self._persistence = persistence
        self._guard: SchedulerOwnershipGuard | None = None
        if not math.isfinite(heartbeat_seconds) or heartbeat_seconds <= 0:
            raise ValueError("Expected a positive heartbeat interval")
        self._heartbeat_seconds = heartbeat_seconds
        self._worker_id = worker_id or str(uuid4())
        if not self._worker_id.strip() or len(self._worker_id) > 128:
            raise ValueError("Invalid worker identifier")

    @property
    def monitoring_id(self) -> str:
        return worker_label(self._worker_id)

    def uses_persistence(self, store: ScrapePersistence) -> bool:
        return self._persistence is store

    def bind_guard(self, guard: SchedulerOwnershipGuard) -> None:
        if self._guard is not None or not guard.is_owned:
            raise OwnershipLost("Expected a fresh owned scheduler binding")
        self._guard = guard

    def _lost(self) -> bool:
        return self._guard is not None and not self._guard.is_owned

    async def run(self, target: ScrapeTarget, scheduled_at: datetime) -> RunResult:
        """Run one slot. Empty batches return FAILED. Other failures propagate.

        Persistence owns each synchronous transaction. No session is held by
        the worker across the asynchronous fetch.
        """
        # Creation errors (including duplicate slots) have no new run to fail.
        run_id = self._persistence.create_run(target.id, scheduled_at)
        return await self._execute(target, run_id)

    async def run_pending(self, run_id: UUID, scheduled_at: datetime) -> RunResult:
        """Process a durable job. Task.cancel(Category...) conveys the interruption.

        An unlabelled cancellation interrupts the worker. Administrative callers
        must explicitly supply Category.ADMINISTRATIVE_CANCELLATION.
        """
        if self._guard is None and getattr(self._persistence, "requires_scheduler_guard", False) is True:
            raise OwnershipLost("Scheduled claims require an active scheduler guard")
        submit = self._guard.admit if self._guard is not None else asyncio.to_thread
        claim = asyncio.create_task(submit(
            self._persistence.claim_pending, run_id, scheduled_at, worker_id=self._worker_id,
        ))
        try:
            owned = await asyncio.shield(claim)
        except asyncio.CancelledError as cancelled:
            # A database thread may commit after cancellation. Only fail a run
            # if this worker actually obtained the claim.
            owned = await claim
            if owned is not None and owned != "FAILED":
                await self._cancel_claim(run_id, owned.token, cancelled)
            raise
        if self._lost():
            raise OwnershipLost("Ownership lost during claim")
        if owned == "FAILED":
            return RunResult(run_id, "FAILED", None, 0)
        if owned is None:
            return RunResult(run_id, "SKIPPED", None, 0)

        writing = asyncio.Event()
        execution = asyncio.create_task(self._execute(
            owned.target, run_id, token=owned.token, writing=writing,
        ))
        heartbeat = asyncio.create_task(self._heartbeat(run_id, owned.token))
        try:
            done, _ = await asyncio.wait((execution, heartbeat), return_when=asyncio.FIRST_COMPLETED)
            if execution in done:
                return execution.result()
            # Stop collection on renewal failure. In-flight database writes
            # remain fenced and a lost connection can be recovered by expiry.
            if writing.is_set():
                # Renewal may have waited behind our own terminal transaction.
                # Let the fenced write decide the outcome.
                return await asyncio.shield(execution)
            heartbeat.result()
            raise RunStateError("Heartbeat stopped unexpectedly")
        except asyncio.CancelledError as cancelled:
            if writing.is_set():
                await asyncio.gather(execution, return_exceptions=True)
            else:
                execution.cancel()
                await self._cancel_claim(run_id, owned.token, cancelled)
            raise
        finally:
            execution.cancel()
            heartbeat.cancel()
            await asyncio.gather(execution, heartbeat, return_exceptions=True)

    async def _heartbeat(self, run_id: UUID, token: UUID) -> None:
        while True:
            await asyncio.sleep(min(self._heartbeat_seconds, self._persistence.lease_seconds / 2))
            await asyncio.to_thread(self._persistence.renew_lease, run_id, token)

    async def _cancel_claim(
        self, run_id: UUID, token: UUID, cancelled: asyncio.CancelledError,
    ) -> None:
        reason = cancelled.args[0] if cancelled.args else Category.WORKER_INTERRUPTED
        if reason == Category.OWNERSHIP_LOST or self._lost():
            return
        if reason not in (Category.DEPLOYMENT_SHUTDOWN, Category.WORKER_INTERRUPTED,
                          Category.COLLECTION_WINDOW_EXPIRED, Category.ADMINISTRATIVE_CANCELLATION):
            # An unknown explicit cancellation must not silently schedule work.
            reason = Category.ADMINISTRATIVE_CANCELLATION
        reason = Category(reason)

        def record_interruption():
            # A shutdown can escalate while waiting for a default executor thread.
            if not self._lost():
                self._persistence.fail_attempt(
                    run_id, token, interruption(reason),
                    f"Scheduled collection interrupted ({reason.value})",
                )

        try:
            await asyncio.to_thread(record_interruption)
        except RunStateError:
            # A concurrent transaction may already have finished saving the batch.
            return

    async def _execute(
        self, target: ScrapeTarget, run_id: UUID, *, token: UUID | None = None,
        writing: asyncio.Event | None = None,
    ) -> RunResult:
        context = execution.set((run_id, target.id, self._worker_id, getattr(target, "domain", None)))
        try:
            result = await self._collect_and_save(target, run_id, token=token, writing=writing)
            if token is None:
                RecoveryEvent("manual_completion", status=result.status).emit()
            return result
        finally:
            execution.reset(context)

    async def _collect_and_save(
        self, target: ScrapeTarget, run_id: UUID, *, token: UUID | None = None,
        writing: asyncio.Event | None = None,
    ) -> RunResult:
        claimed = token is not None

        async def persist(operation, *args, **kwargs):
            # Scheduled calls use independent sessions in executor threads.
            # Preserve the direct worker's caller-thread session convention.
            if claimed:
                if self._lost():
                    raise OwnershipLost("Ownership lost before worker write")
                if writing is not None:
                    writing.set()
                def write():
                    if self._lost():
                        raise OwnershipLost("Ownership lost before persistence began")
                    return operation(*args, **kwargs)

                return await asyncio.to_thread(write)
            return operation(*args, **kwargs)

        website_url = target.website_url
        response_code = None
        failure = "Could not start scrape run"
        try:
            if not claimed:
                self._persistence.start_run(run_id)

            failure = "Website adapter lookup failed"
            adapter = self._registry.for_target(target)
            if isinstance(adapter, NAVProvider):
                failure = "NAV provider collection failed"
                batch = await adapter.collect(website_url=website_url, fetcher=self._fetcher)
                if not isinstance(batch, NAVBatch):
                    raise TypeError("Expected a NAVBatch")
                response_code = batch.response_code
                try:
                    observations = list(NAVBatch.model_validate(batch).observations)
                except ValidationError as exc:
                    if isinstance(adapter, MFNAVProvider):
                        raise MFNAVValidationError(exc, NAVBatch) from exc
                    raise
            else:
                failure = "Website fetch failed"
                response = await self._fetcher.fetch(website_url)
                response_code = response.status_code
                failure = "Website HTML parsing failed"
                if claimed:
                    await asyncio.to_thread(HTMLParser, response.content)
                else:
                    HTMLParser(response.content)
                failure = "Website adapter extraction failed"
                if claimed:
                    extracted = await asyncio.to_thread(
                        adapter.extract, website_url=website_url, content=response.content,
                    )
                else:
                    extracted = adapter.extract(website_url=website_url, content=response.content)
                failure = "Invalid extracted observation data"
                observations = _validated_batch(extracted)
            if observations:
                failure = "Could not persist scrape observations"
                ownership = {"token": token} if claimed else {}
                status = await persist(
                    self._persistence.save_results, run_id, observations, response_code=response_code,
                    **ownership,
                )
        except (RunStateError, CommitOutcomeUnknown, OwnershipLost):
            # Never turn an uncertain or foreign commit into a new failure write.
            raise
        except Exception as exc:
            if isinstance(exc, (FetchStatusError, RequestDeferred)):
                response_code = exc.status_code
            message = _failure_message(exc, failure)
            stage = {
                "NAV provider collection failed": "nav_collection_failed",
                "Website HTML parsing failed": "html_parse_failed",
                "Website adapter extraction failed": "extraction_failed",
                "Invalid extracted observation data": "validation_failed",
            }.get(failure, "attempt_error")
            if failure == "NAV provider collection failed" and isinstance(exc, (ValueError, TypeError)):
                stage = "nav_validation_failed"
            RecoveryEvent(stage, failure_category=classify(exc).category.value,
                          response_code=response_code).emit(level=logging.WARNING)
            if isinstance(exc, MFNAVValidationError):
                try:
                    logging.getLogger(__name__).warning("%s", json.dumps({
                        "event": "mfnav_validation_detail", "run_id": str(run_id), **exc.diagnostic,
                    }))
                except Exception:
                    # A broken logging sink must not prevent the durable failure write.
                    pass
            # save_results has exited its transaction before control gets here.
            # A failure to record the error must also reach the caller.
            try:
                if token is not None:
                    status = await persist(
                        self._persistence.fail_attempt, run_id, token, classify(exc), message,
                        response_code=response_code,
                    )
                    if status == "PENDING":
                        return RunResult(run_id, status, response_code, 0)
                else:
                    await persist(
                        self._persistence.record_failure, run_id, message, response_code=response_code,
                    )
            except (RunStateError, CommitOutcomeUnknown, OwnershipLost):
                raise
            except Exception as recording_error:
                raise ScrapeWorkerError(
                    run_id, f"{message}. Could not record failure", response_code,
                ) from recording_error
            raise ScrapeWorkerError(run_id, message, response_code) from exc

        if not observations:
            # save_results delegates empty batches to record_failure. Keep this
            # outside the handler so a failed failure write is never retried.
            status = await persist(
                self._persistence.save_results, run_id, observations, response_code=response_code,
                **({"token": token} if claimed else {}),
            )
        return RunResult(run_id, status, response_code, len(observations))

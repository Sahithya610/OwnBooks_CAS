"""Worker unit tests. Use --noconftest to bypass the shared schema setup."""

import asyncio
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, call, create_autospec, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.scraping.adapters.base import ExtractionResult, NAVBatch, WebsiteAdapter
from app.scraping.adapters.mfnav import MFNAVProvider, MFNAVValidationError
from app.scraping.adapters.registry import AdapterNotFoundError, AdapterRegistry
from app.scraping.fetcher import (
    FetchConnectionError,
    FetchResult,
    FetchStatusError,
    FetchTimeoutError,
    HTTPFetcher,
    ResponseTooLargeError,
    UnsafeURLError,
    UnsupportedContentTypeError,
)
from app.scraping.rate_limiter import RequestDeferred

from app.scraping.models import ScrapeTarget
from app.scraping.persistence import CommitOutcomeUnknown, RunStateError, ScrapePersistence
from app.scraping.worker import RunResult, ScrapeWorker, ScrapeWorkerError


SLOT = datetime(2026, 12, 28, 11, 30, tzinfo=timezone.utc)
URL = "https://example.org/funds"
HTML = "<html><body><p>Example Equity Fund</p></body></html>"
FIRST = ExtractionResult(
    fund_name="Example Equity Fund",
    observation_date=date(2026, 12, 27),
    closing_units=Decimal("1234.567890"),
)
SECOND = ExtractionResult(
    fund_name="Example Income Fund",
    observation_date=date(2026, 12, 27),
    closing_units=Decimal("0.000000"),
)


@pytest.fixture
def case():
    target = ScrapeTarget(
        id=uuid4(), company_name="Example", website_url=URL,
        domain="example.org", is_active=True,
    )
    run_id = uuid4()
    fetcher = create_autospec(HTTPFetcher, instance=True, spec_set=True)
    registry = create_autospec(AdapterRegistry, instance=True, spec_set=True)
    adapter = create_autospec(WebsiteAdapter, instance=True, spec_set=True)
    store = create_autospec(ScrapePersistence, instance=True, spec_set=True)
    timeline = Mock()
    timeline.attach_mock(store, "store")
    timeline.attach_mock(fetcher, "fetcher")
    timeline.attach_mock(registry, "registry")
    timeline.attach_mock(adapter, "adapter")

    store.create_run.return_value = run_id
    store.save_results.return_value = "SUCCESS"
    fetcher.fetch.return_value = FetchResult(
        requested_url=URL,
        final_url="https://example.org/funds/latest",
        status_code=200,
        content_type="text/html",
        content=HTML,
        fetched_at=SLOT,
        size_bytes=len(HTML.encode("utf-8")),
        redirect_count=1,
    )
    registry.for_target.return_value = adapter
    adapter.extract.return_value = [FIRST]
    return SimpleNamespace(
        target=target, run_id=run_id, fetcher=fetcher, registry=registry,
        adapter=adapter, store=store, timeline=timeline,
        worker=ScrapeWorker(fetcher, registry, store),
    )


def execute(case):
    return asyncio.run(case.worker.run(case.target, SLOT))


def assert_failure(case, message, code, cause):
    with pytest.raises(ScrapeWorkerError) as caught:
        execute(case)
    error = caught.value
    assert error.run_id == case.run_id
    assert error.response_code == code
    assert str(error) == message
    if isinstance(cause, type):
        assert isinstance(error.__cause__, cause)
    else:
        assert error.__cause__ is cause
    case.store.record_failure.assert_called_once_with(
        case.run_id, message, response_code=code,
    )
    case.store.save_results.assert_not_called()


@pytest.mark.parametrize("rows", [
    pytest.param([FIRST], id="single"),
    pytest.param([FIRST, SECOND], id="multiple-including-zero"),
    pytest.param([FIRST, SECOND, FIRST], id="duplicates-preserved-in-order"),
])
def test_success_and_dependency_order(case, rows):
    case.adapter.extract.return_value = list(rows)
    assert execute(case) == RunResult(case.run_id, "SUCCESS", 200, len(rows))
    case.fetcher.fetch.assert_awaited_once_with(URL)
    assert case.timeline.mock_calls == [
        call.store.create_run(case.target.id, SLOT),
        call.store.start_run(case.run_id),
        call.registry.for_target(case.target),
        call.fetcher.fetch(URL),
        call.adapter.extract(website_url=URL, content=HTML),
        call.store.save_results(case.run_id, rows, response_code=200),
    ]
    case.store.record_failure.assert_not_called()


@pytest.mark.parametrize("exc, message, code", [
    (FetchConnectionError("private"), "Website connection failed", None),
    (FetchTimeoutError("private"), "Website fetch timed out", None),
    (RequestDeferred(90, 429), "Request deferred by provider cooldown", 429),
    (UnsupportedContentTypeError("private"), "Unsupported website content type or encoding", None),
    (FetchStatusError(503), "Website returned HTTP 503", 503),
    (FetchStatusError(404), "Website returned HTTP 404", 404),
    (UnsafeURLError("private"), "Website URL or redirect rejected by safety policy", None),
    (ResponseTooLargeError("private"), "Website response exceeded the size limit", None),
])
def test_fetch_failures_stop_before_extraction(case, exc, message, code):
    case.fetcher.fetch.side_effect = exc
    assert_failure(case, message, code, exc)
    case.fetcher.fetch.assert_awaited_once_with(URL)
    case.registry.for_target.assert_called_once_with(case.target)
    case.adapter.extract.assert_not_called()


def test_blank_html_fails_before_extraction(case):
    case.fetcher.fetch.return_value = replace(
        case.fetcher.fetch.return_value, content=" ", size_bytes=1,
    )
    assert_failure(case, "Website HTML parsing failed", 200, ValueError)
    case.registry.for_target.assert_called_once_with(case.target)
    case.adapter.extract.assert_not_called()


def test_missing_adapter(case):
    exc = AdapterNotFoundError(URL)
    case.registry.for_target.side_effect = exc
    assert_failure(case, "No adapter registered for this website", None, exc)
    case.fetcher.fetch.assert_not_awaited()
    case.registry.for_target.assert_called_once_with(case.target)
    case.adapter.extract.assert_not_called()


def test_adapter_exception_preserves_nonstandard_success_code(case):
    case.fetcher.fetch.return_value = replace(case.fetcher.fetch.return_value, status_code=203)
    exc = RuntimeError("sensitive source content")
    case.adapter.extract.side_effect = exc
    assert_failure(case, "Website adapter extraction failed", 203, exc)
    case.adapter.extract.assert_called_once_with(website_url=URL, content=HTML)


@pytest.mark.parametrize("rows, cause", [
    (None, TypeError),
    ([FIRST, {"fund_name": "incomplete"}], TypeError),
    ([FIRST, SECOND.model_copy(update={"closing_units": Decimal("-0.0000004")})], ValidationError),
])
def test_invalid_batch_never_saves_even_valid_prefix(case, rows, cause):
    case.adapter.extract.return_value = rows
    assert_failure(case, "Invalid extracted observation data", 200, cause)


def test_mfnav_batch_revalidation_keeps_cause_and_redacts_input(case, caplog):
    provider = create_autospec(MFNAVProvider, instance=True)
    case.registry.for_target.return_value = provider
    secret = "Authorization: Bearer private-header-value"
    provider.collect.return_value = NAVBatch.model_construct(
        observations=({"fund_name": secret},), response_code=200,
    )
    with pytest.raises(ScrapeWorkerError) as caught:
        execute(case)
    error = caught.value
    wrapped = error.__cause__
    assert isinstance(wrapped, MFNAVValidationError)
    assert isinstance(wrapped.__cause__, ValidationError)
    assert wrapped.diagnostic["error_count"] == wrapped.__cause__.error_count()
    assert "model=NAVBatch page=1 record_index=0 field=observation_date code=missing" in str(error)
    assert "private-header-value" not in str(error) + caplog.text
    case.store.record_failure.assert_called_once_with(case.run_id, str(error), response_code=200)
    case.store.save_results.assert_not_called()


def test_empty_batch_delegates_failure_once(case):
    case.adapter.extract.return_value = []
    # Persistence records the empty batch as FAILED inside save_results.
    case.store.save_results.return_value = "FAILED"
    assert execute(case) == RunResult(case.run_id, "FAILED", 200, 0)
    case.store.save_results.assert_called_once_with(case.run_id, [], response_code=200)
    case.store.record_failure.assert_not_called()


def test_empty_batch_failure_write_is_not_retried(case):
    case.adapter.extract.return_value = []
    exc = SQLAlchemyError("failure write unavailable")
    case.store.save_results.side_effect = exc
    with pytest.raises(SQLAlchemyError) as caught:
        execute(case)
    assert caught.value is exc
    case.store.save_results.assert_called_once_with(case.run_id, [], response_code=200)
    case.store.record_failure.assert_not_called()


def test_save_exception_unwinds_before_separate_failure_recording(case):
    events = []
    exc = SQLAlchemyError("private SQL")

    def fail_save(*args, **kwargs):
        try:
            raise exc
        finally:
            # Simulate the transaction context exiting while the exception propagates.
            events.append("save unwound")

    def record_failure(*args, **kwargs):
        events.append("record failure")

    case.store.save_results.side_effect = fail_save
    case.store.record_failure.side_effect = record_failure
    with pytest.raises(ScrapeWorkerError) as caught:
        execute(case)
    assert caught.value.__cause__ is exc
    assert caught.value.response_code == 200
    assert events == ["save unwound", "record failure"]
    case.store.save_results.assert_called_once_with(case.run_id, [FIRST], response_code=200)
    case.store.record_failure.assert_called_once_with(
        case.run_id, "Could not persist scrape observations", response_code=200,
    )


def test_unknown_commit_never_replays_or_marks_failed(case):
    case.store.save_results.side_effect = CommitOutcomeUnknown("Unable to confirm")
    with pytest.raises(CommitOutcomeUnknown):
        execute(case)
    case.store.save_results.assert_called_once()
    case.store.record_failure.assert_not_called()


def test_creation_failure_has_no_run_to_fail(case):
    exc = SQLAlchemyError("duplicate scheduled slot")
    case.store.create_run.side_effect = exc
    with pytest.raises(SQLAlchemyError) as caught:
        execute(case)
    assert caught.value is exc
    assert case.timeline.mock_calls == [call.store.create_run(case.target.id, SLOT)]


def test_start_failure_records_failure_without_fetching(case):
    exc = SQLAlchemyError("private")
    case.store.start_run.side_effect = exc
    assert_failure(case, "Could not start scrape run", None, exc)
    case.store.start_run.assert_called_once_with(case.run_id)
    case.fetcher.fetch.assert_not_called()


def test_recording_failure_surfaces_both_errors_without_retry(case):
    original = FetchStatusError(502)
    recording = SQLAlchemyError("private SQL")
    case.fetcher.fetch.side_effect = original
    case.store.record_failure.side_effect = recording
    with pytest.raises(ScrapeWorkerError) as caught:
        execute(case)
    error = caught.value
    assert error.run_id == case.run_id and error.response_code == 502
    assert str(error) == "Website returned HTTP 502. Could not record failure"
    assert error.__cause__ is recording
    assert recording.__context__ is original
    case.store.record_failure.assert_called_once_with(
        case.run_id, "Website returned HTTP 502", response_code=502,
    )
    case.store.save_results.assert_not_called()


@pytest.mark.parametrize("stage", ["start_run", "save_results"])
def test_terminal_state_never_overwritten(case, stage):
    exc = RunStateError("Cannot modify a SUCCESS run")
    getattr(case.store, stage).side_effect = exc
    with pytest.raises(RunStateError) as caught:
        execute(case)
    assert caught.value is exc
    case.store.record_failure.assert_not_called()
    if stage == "start_run":
        case.fetcher.fetch.assert_not_called()
        case.store.save_results.assert_not_called()
    else:
        case.store.save_results.assert_called_once_with(case.run_id, [FIRST], response_code=200)

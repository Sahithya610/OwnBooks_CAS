"""Complete-job timing and classification without network or database access."""

import ssl
from datetime import datetime, timedelta, timezone

import pytest

from app.scraping.fetcher import FetchConnectionError, FetchStatusError, UnsafeURLError
from app.scraping.rate_limiter import RequestDeferred
from app.scraping.retry_policy import Category, JobRetryPolicy, classify


NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
POLICY = JobRetryPolicy(sample=lambda: 0.5)


@pytest.mark.parametrize(("exc", "count", "seconds"), [
    (FetchStatusError(503), 0, 67.5),
    (FetchStatusError(503), 1, 187.5),
    (FetchStatusError(503), 2, None),
    (FetchStatusError(429, "800"), 0, 800),
    (FetchStatusError(503, "Mon, 28 Dec 2026 12:05:00 GMT"), 0, 300),
    (RequestDeferred(400, 429), 1, 400),
    (RequestDeferred(float("inf"), 429), 0, None),
    (FetchStatusError(429, "1500"), 0, None),
    (FetchStatusError(403), 0, None),
    (UnsafeURLError(), 0, None),
    (ValueError(), 0, None),
])
def test_job_retry_decision(exc, count, seconds):
    due = POLICY.next_retry(classify(exc), retry_count=count, now=NOW, deadline=NOW + POLICY.max_age)
    assert due == (None if seconds is None else NOW + timedelta(seconds=seconds))


def test_tls_failure_stays_permanent():
    error = FetchConnectionError()
    error.__cause__ = ssl.SSLCertVerificationError()
    failure = classify(error)
    assert failure.category == Category.TLS
    assert not failure.retryable


def test_backoff_cap_includes_jitter():
    policy = JobRetryPolicy(max_retries=5, sample=lambda: 1)
    assert policy.next_retry(
        classify(FetchStatusError(502)), retry_count=3, now=NOW, deadline=NOW + policy.max_age,
    ) == NOW + timedelta(seconds=600)

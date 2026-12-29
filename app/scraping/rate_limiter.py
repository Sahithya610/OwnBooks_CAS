"""Single-event-loop GET admission and retry coordination."""

import asyncio
import logging
import math
import random
import re
import ssl
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Protocol, TypeVar

import httpx

from app.scraping.request_policies import DomainPolicy, RequestPolicies
from app.scraping.monitoring import RecoveryEvent
from app.scraping.monitoring_schemas import Provider


class FetchError(Exception):
    """Base class for download failures."""


class FetchStatusError(FetchError):
    """The destination returned an unsuccessful HTTP status."""

    def __init__(self, status_code: int, retry_after: str | None = None) -> None:
        self.status_code = status_code
        self.retry_after = retry_after
        super().__init__(f"Unexpected HTTP status {status_code}")


class RequestDeferred(FetchError):
    """A provider cooldown exceeds the permitted inline wait."""

    def __init__(self, remaining: float, status_code: int | None):
        self.remaining_seconds = remaining
        self.status_code = status_code
        super().__init__("Provider cooldown exceeds inline wait limit")


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Return a relative delay, ignoring malformed or timezone-less dates."""
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        # Avoid converting attacker-controlled, arbitrarily long integers.
        digits = value.lstrip("0") or "0"
        return float(digits) if len(digits) <= 15 else math.inf
    try:
        until = parsedate_to_datetime(value)
        if until.tzinfo is None:
            # The legacy HTTP asctime form has an implicit UTC timezone.
            if not re.fullmatch(r"[A-Za-z]{3} [A-Za-z]{3} [ 0-9][0-9] \d{2}:\d{2}:\d{2} \d{4}", value):
                return None
            until = until.replace(tzinfo=timezone.utc)
        return max(0.0, (until - now).total_seconds())
    except (ValueError, TypeError, OverflowError, IndexError):
        return None


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 2
    initial_delay: float = 1.0
    multiplier: float = 2.0
    max_delay: float = 15.0
    jitter_seconds: float = 0.25

    def __post_init__(self) -> None:
        if type(self.max_retries) is not int or self.max_retries < 0:
            raise ValueError("Retries must be a nonnegative integer")
        for value in (self.initial_delay, self.multiplier, self.max_delay, self.jitter_seconds):
            if not math.isfinite(value) or value < 0:
                raise ValueError("Invalid backoff setting")
        if self.initial_delay <= 0 or self.multiplier < 1 or self.max_delay <= 0:
            raise ValueError("Expected positive delays and multiplier >= 1")

    def delay(self, retry: int, sample: float) -> float:
        """Zero-based retry number. The cap includes additive jitter."""
        if retry < 0 or not 0 <= sample <= 1:
            raise ValueError("Invalid retry number or jitter sample")
        try:
            base = self.initial_delay * self.multiplier ** retry
        except OverflowError:
            return self.max_delay
        return min(self.max_delay, base + sample * self.jitter_seconds)


class _Domain:
    def __init__(self, policy: DomainPolicy):
        self.policy = policy
        self.slots = asyncio.Semaphore(policy.max_concurrent_requests)
        self.starts: deque[float] = deque()
        self.next_start = self.cooldown = 0.0
        self.cooldown_status: int | None = None
        self.requests = self.successful = self.failed = self.cancelled = 0
        self.http_429 = self.http_5xx = self.http_retries = self.deferrals = 0
        self.concurrent = self.retry_after_count = 0
        self.elapsed = self.retry_after_seconds = 0.0

    def pause(self, until: float, status: int | None) -> None:
        if until > self.cooldown:
            self.cooldown = until
            self.cooldown_status = status

    def delay(self, now: float, max_cooldown: float) -> float:
        if self.cooldown - now > max_cooldown:
            raise RequestDeferred(self.cooldown - now, self.cooldown_status)
        while self.starts and self.starts[0] + self.policy.window_seconds <= now:
            self.starts.popleft()
        ready = max(self.next_start, self.cooldown)
        if len(self.starts) >= self.policy.requests_per_window:
            ready = max(ready, self.starts[0] + self.policy.window_seconds)
        return max(0.0, ready - now)


T = TypeVar("T")
# Report headers synchronously before yielding control or consuming the body.
Report = Callable[[int, str | None, str | None], None]


class GETCoordinator(Protocol):
    """Injectable boundary for a future shared/distributed implementation."""

    async def get(
        self, url: str, resolve: Callable[[], Awaitable[str]],
        send: Callable[[str, Report], Awaitable[T]],
    ) -> T: ...


class RequestCoordinator:
    """Share one instance across all fetchers on one asyncio event loop."""

    def __init__(
        self, *, max_concurrent: int = 16, policies: RequestPolicies | None = None,
        retry: RetryPolicy = RetryPolicy(), max_cooldown: float = 20.0,
        clock: Callable[[], float] = time.monotonic,
        utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        random_sample: Callable[[], float] = random.random,
    ):
        if type(max_concurrent) is not int or max_concurrent < 1:
            raise ValueError("Global concurrency must be a positive integer")
        if not math.isfinite(max_cooldown) or max_cooldown < 0:
            raise ValueError("Invalid maximum inline cooldown")
        self._global = asyncio.Semaphore(max_concurrent)
        self._domains: dict[str, _Domain] = {}
        self._policies = policies or RequestPolicies()
        self._retry = retry
        self._max_cooldown = max_cooldown
        self._clock, self._utcnow, self._sleep = clock, utcnow, sleep
        self._random = random_sample

    def snapshot(self) -> list[Provider]:
        """Read on the owning loop. Counters cover this coordinator's lifetime."""
        now = self._clock()
        result = []
        for key, d in sorted(self._domains.items()):
            seconds = max(0.0, d.cooldown - now)
            finished = d.successful + d.failed + d.cancelled
            result.append(Provider(
                domain=key, provider="MFNAV" if key == "mfnav.in" else key,
                requests=d.requests, successful=d.successful, failed=d.failed, cancelled=d.cancelled,
                http_429=d.http_429, http_5xx=d.http_5xx, http_retries=d.http_retries,
                retry_after_count=d.retry_after_count, deferrals=d.deferrals, concurrent=d.concurrent,
                retry_after_seconds=d.retry_after_seconds if math.isfinite(d.retry_after_seconds) else None,
                cooldown_seconds=seconds if math.isfinite(seconds) else None,
                cooldown_active=seconds > 0, average_seconds=d.elapsed / finished if finished else None,
            ))
        return result

    def _sample(self) -> float:
        sample = self._random()
        if not 0 <= sample <= 1:
            raise ValueError("Expected a random sample between zero and one")
        return sample

    def _domain(self, url: str) -> _Domain:
        key, policy = self._policies.for_url(url)
        if key not in self._domains:
            domain = _Domain(policy)
            domain.key = key
            domain.next_start = self._clock() + self._sample() * policy.jitter_seconds
            self._domains[key] = domain
        return self._domains[key]

    async def _attempt(
        self, domain: _Domain, resolve: Callable[[], Awaitable[str]],
        send: Callable[[str, Report], Awaitable[T]], report: Report,
    ) -> T:
        address = None
        while True:
            delay = domain.delay(self._clock(), self._max_cooldown)
            if delay:
                await self._sleep(delay)
                continue
            # Never sleep with either semaphore held. Recheck after queueing
            # and DNS because another request may have published a cooldown.
            async with domain.slots, self._global:
                if domain.delay(self._clock(), self._max_cooldown):
                    continue
                if address is None:
                    address = await resolve()
                now = self._clock()
                if domain.delay(now, self._max_cooldown):
                    continue
                # No await between checking and reserving this start.
                policy = domain.policy
                domain.next_start = now + policy.min_interval_seconds + self._sample() * policy.jitter_seconds
                domain.starts.append(now)
                return await send(address, report)

    async def get(
        self, url: str, resolve: Callable[[], Awaitable[str]],
        send: Callable[[str, Report], Awaitable[T]],
    ) -> T:
        """Retry only a single safe GET hop. Each retry re-enters admission."""
        domain = self._domain(url)
        key = domain.key
        temporary = (429, 500, 502, 503, 504)

        def report(status: int, header: str | None, redirect: str | None = None) -> None:
            nonlocal reported, response_code
            reported = True
            response_code = status
            domain.http_429 += int(status == 429)
            domain.http_5xx += int(500 <= status < 600)
            delay = parse_retry_after(header, self._utcnow())
            if delay is not None:
                domain.retry_after_count += 1
                domain.retry_after_seconds += delay
                until = self._clock() + delay
                domain.pause(until, status)
                if redirect:
                    self._domain(redirect).pause(until, status)
            if status in temporary:
                backoff(status)

        def backoff(status: int | None) -> None:
            delay = self._retry.delay(attempt, self._sample())
            domain.next_start = max(domain.next_start, self._clock() + delay)

        async def measured(address: str, callback: Report) -> T:
            started = time.monotonic()
            domain.requests += 1
            domain.http_retries += int(attempt > 0)
            domain.concurrent += 1
            outcome = "http_failed"
            try:
                result = await send(address, callback)
            except asyncio.CancelledError:
                domain.cancelled += 1
                outcome = "http_cancelled"
                raise
            except Exception:
                domain.failed += 1
                raise
            else:
                domain.successful += 1
                outcome = "http_completed"
                return result
            finally:
                domain.concurrent -= 1
                domain.elapsed += time.monotonic() - started
                RecoveryEvent(outcome, domain=key, attempt_number=attempt + 1,
                              response_code=response_code).emit(level=logging.DEBUG)

        for attempt in range(self._retry.max_retries + 1):
            reported = False
            response_code = None
            try:
                return await self._attempt(domain, resolve, measured, report)
            except RequestDeferred:
                domain.deferrals += 1
                RecoveryEvent("http_deferred", domain=key).emit(level=logging.DEBUG)
                raise
            except FetchStatusError as exc:
                if not reported:
                    report(exc.status_code, exc.retry_after)
                if exc.status_code not in temporary or attempt == self._retry.max_retries:
                    raise
            except (httpx.TimeoutException, httpx.NetworkError, OSError) as exc:
                if _tls_failure(exc):
                    raise
                backoff(None)
                if attempt == self._retry.max_retries:
                    raise
        raise AssertionError("Unreachable retry state")


def _tls_failure(error: BaseException) -> bool:
    """HTTPX may wrap certificate errors in both HTTPcore and transport errors."""
    seen = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, ssl.SSLError):
            return True
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    return False

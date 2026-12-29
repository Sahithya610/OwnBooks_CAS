"""Complete collection decisions. HTTP admission and retries stay in RequestCoordinator."""

import math
import random
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

from app.scraping.adapters.registry import AdapterNotFoundError
from app.scraping.fetcher import (
    FetchConnectionError, FetchStatusError, FetchTimeoutError, ResponseTooLargeError,
    UnsafeURLError, UnsupportedContentTypeError,
)
from app.scraping.rate_limiter import RequestDeferred, parse_retry_after


class Category(StrEnum):
    TIMEOUT = "TIMEOUT"
    NETWORK = "NETWORK"
    DNS = "DNS"
    TLS = "TLS"
    COOLDOWN = "COOLDOWN"
    SERVER = "SERVER"
    HTTP = "HTTP"
    UNSAFE = "UNSAFE"
    CONTENT = "CONTENT"
    SIZE = "SIZE"
    ADAPTER = "ADAPTER"
    INVALID = "INVALID"
    EMPTY = "EMPTY"
    DATABASE = "DATABASE"
    DATABASE_TEMPORARY = "DATABASE_TEMPORARY"
    INTERRUPTED = "INTERRUPTED"
    DEPLOYMENT_SHUTDOWN = "DEPLOYMENT_SHUTDOWN"
    WORKER_INTERRUPTED = "WORKER_INTERRUPTED"
    OWNERSHIP_LOST = "OWNERSHIP_LOST"
    COLLECTION_WINDOW_EXPIRED = "COLLECTION_WINDOW_EXPIRED"
    ADMINISTRATIVE_CANCELLATION = "ADMINISTRATIVE_CANCELLATION"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class Failure:
    category: Category
    retryable: bool = False
    cooldown_seconds: float = 0
    retry_after: str | None = None


def interruption(reason: Category) -> Failure:
    """Only an owner may record an interruption. Lost ownership is never a write."""
    if reason in (Category.DEPLOYMENT_SHUTDOWN, Category.WORKER_INTERRUPTED):
        return Failure(reason, retryable=True)
    if reason in (Category.COLLECTION_WINDOW_EXPIRED, Category.ADMINISTRATIVE_CANCELLATION):
        return Failure(reason)
    raise ValueError("Not a recordable interruption")


def classify(exc: Exception) -> Failure:
    """Unknown and deterministic failures fail closed. Never parse exception text."""
    if isinstance(exc, RequestDeferred):
        return Failure(Category.COOLDOWN, True, exc.remaining_seconds)
    if isinstance(exc, FetchStatusError):
        if exc.status_code == 429:
            return Failure(Category.COOLDOWN, True, retry_after=exc.retry_after)
        if exc.status_code in (500, 502, 503, 504):
            return Failure(Category.SERVER, True, retry_after=exc.retry_after)
        return Failure(Category.HTTP)
    if isinstance(exc, FetchConnectionError):
        cause: BaseException | None = exc
        seen = set()
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            if isinstance(cause, ssl.SSLError):
                return Failure(Category.TLS)
            if isinstance(cause, socket.gaierror):
                return Failure(Category.DNS, cause.errno == socket.EAI_AGAIN)
            cause = cause.__cause__ or cause.__context__
        return Failure(Category.NETWORK, True)
    if isinstance(exc, FetchTimeoutError):
        return Failure(Category.TIMEOUT, True)
    if isinstance(exc, PoolTimeout):
        return Failure(Category.DATABASE_TEMPORARY, True)
    if isinstance(exc, DBAPIError):
        state = getattr(exc.orig, "sqlstate", None)
        if exc.connection_invalidated or state in {"40001", "40P01", "55P03", "57P01"}:
            return Failure(Category.DATABASE_TEMPORARY, True)
        return Failure(Category.DATABASE)
    if isinstance(exc, AdapterNotFoundError):
        return Failure(Category.ADAPTER)
    if isinstance(exc, UnsafeURLError):
        return Failure(Category.UNSAFE)
    if isinstance(exc, UnsupportedContentTypeError):
        return Failure(Category.CONTENT)
    if isinstance(exc, ResponseTooLargeError):
        return Failure(Category.SIZE)
    if isinstance(exc, (ValueError, TypeError)):
        return Failure(Category.INVALID)
    return Failure(Category.UNKNOWN)


@dataclass(frozen=True)
class JobRetryPolicy:
    max_retries: int = 2
    initial_delay: float = 60
    multiplier: float = 3
    max_delay: float = 600
    jitter_seconds: float = 15
    max_age: timedelta = timedelta(minutes=25)
    sample: Callable[[], float] = random.random

    def __post_init__(self) -> None:
        if type(self.max_retries) is not int or self.max_retries < 0:
            raise ValueError("Expected a nonnegative integer retry budget")
        if (not all(math.isfinite(x) for x in (
            self.initial_delay, self.multiplier, self.max_delay, self.jitter_seconds
        )) or self.initial_delay <= 0 or self.max_delay <= 0 or self.multiplier < 1
                or self.jitter_seconds < 0 or self.max_age <= timedelta(0)):
            raise ValueError("Invalid job retry timing")

    def next_retry(
        self, failure: Failure, *, retry_count: int, now: datetime, deadline: datetime,
    ) -> datetime | None:
        """Return an eligible start instant, or None for permanent/exhausted attempts."""
        if now.utcoffset() is None or deadline.utcoffset() is None or retry_count < 0:
            raise ValueError("Expected aware timestamps and nonnegative retry count")
        if not failure.retryable or retry_count >= self.max_retries or now >= deadline:
            return None
        sample = self.sample()
        if not 0 <= sample <= 1:
            raise ValueError("Invalid jitter sample")
        try:
            delay = self.initial_delay * float(self.multiplier) ** retry_count
        except OverflowError:
            delay = self.max_delay
        delay = min(self.max_delay, delay + self.jitter_seconds * sample)
        cooldown = parse_retry_after(failure.retry_after, now) or 0
        seconds = max(delay, cooldown, failure.cooldown_seconds)
        if seconds >= (deadline - now).total_seconds():
            return None
        retry = now + timedelta(seconds=seconds)
        return retry if retry < deadline else None

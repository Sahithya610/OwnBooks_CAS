"""Deterministic GET coordination tests without external services or wall-clock sleeps."""

import asyncio
import ssl
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from app.scraping.fetcher import FetchStatusError, UnsafeURLError, UnsupportedContentTypeError
from app.scraping.rate_limiter import (
    RequestCoordinator, RequestDeferred, RetryPolicy, parse_retry_after,
)
from app.scraping.request_policies import DomainPolicy, RequestPolicies


URL = "https://example.org/a"
OTHER = "https://other.org/"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
FAST = DomainPolicy(100, 60, 0, 8, 0)


class Clock:
    def __init__(self):
        self.now = 0.0
        self.delays = []

    async def sleep(self, delay):
        self.delays.append(delay)
        self.now += delay

    def coordinator(self, **options):
        options.setdefault("policies", RequestPolicies(default=FAST))
        options.setdefault("sleep", self.sleep)
        options.setdefault("random_sample", lambda: 0)
        return RequestCoordinator(clock=lambda: self.now, utcnow=lambda: NOW, **options)


async def resolve():
    return "93.184.216.34"


async def ok(address, report):
    report(200, None, None)
    return "ok"


@pytest.mark.parametrize("same_host,expected", [(False, 3), (True, 2)])
def test_global_and_host_concurrency(same_host, expected):
    async def scenario():
        manager = Clock().coordinator(
            max_concurrent=3, policies=RequestPolicies(default=DomainPolicy(100, 60, 0, 2, 0)),
        )
        active = peak = 0
        release = asyncio.Event()
        full = asyncio.Event()

        async def send(address, report):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == expected:
                full.set()
            await release.wait()
            active -= 1

        async with asyncio.TaskGroup() as group:
            for i in range(12):
                url = URL if same_host else f"https://host{i}.example.org/"
                group.create_task(manager.get(url, resolve, send))
            await asyncio.wait_for(full.wait(), 2)
            release.set()
        assert peak == expected

    asyncio.run(scenario())


def test_cancellation_and_errors_release_both_permits():
    async def scenario():
        manager = Clock().coordinator(
            max_concurrent=1, policies=RequestPolicies(default=DomainPolicy(100, 60, 0, 1, 0)),
        )
        entered = asyncio.Event()

        async def block(address, report):
            entered.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(manager.get(URL, resolve, block))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ValueError):
            await asyncio.wait_for(manager.get(URL, resolve, AsyncMock(side_effect=ValueError)), 2)
        assert await asyncio.wait_for(manager.get(URL, resolve, ok), 2) == "ok"

    asyncio.run(scenario())


def test_rolling_window_normalization_grouping_and_subdomains():
    async def scenario():
        clock = Clock()
        manager = clock.coordinator(policies=RequestPolicies(
            {"EXAMPLE.org.": DomainPolicy(2, 10, 0, 2, 0),
             "nav.example.org": DomainPolicy(10, 60, 1, 1, 0)},
            groups={"mirror.example.org": "example.org"},
        ))
        await manager.get(URL, resolve, ok)
        await manager.get("http://Example.ORG.:80/b", resolve, ok)
        await manager.get("https://nav.example.org/a", resolve, ok)
        assert clock.now == 0
        await manager.get("https://nav.example.org/b", resolve, ok)
        assert clock.now == 1
        await manager.get("https://mirror.example.org/c", resolve, ok)
        assert clock.now == 10

    asyncio.run(scenario())


def test_additive_spacing_jitter():
    clock = Clock()
    manager = clock.coordinator(
        policies=RequestPolicies(default=DomainPolicy(10, 60, 2, 1, 0.4)),
        random_sample=lambda: 0.5,
    )

    async def scenario():
        await manager.get(URL, resolve, ok)
        first = clock.now
        await manager.get(URL, resolve, ok)
        assert first == pytest.approx(0.2)
        assert clock.now - first == pytest.approx(2.2)

    asyncio.run(scenario())


@pytest.mark.parametrize("value,expected", [
    (" 15 ", 15), ("0", 0), ("Thu, 01 Jan 2026 00:00:12 GMT", 12),
    ("Thu, 01 Jan 2026 01:00:12 +0100", 12),
    ("Thu Jan  1 00:00:12 2026", 12),
    ("Wed, 31 Dec 2025 23:00:00 GMT", 0), (None, None),
    ("-1", None), ("garbage", None), ("1.2", None),
])
def test_retry_after(value, expected):
    assert parse_retry_after(value, NOW) == expected


def test_cooldown_announced_during_dns_blocks_pending_request():
    async def scenario():
        clock = Clock()
        manager = clock.coordinator()
        resolving, resume = asyncio.Event(), asyncio.Event()

        async def delayed_dns():
            resolving.set()
            await resume.wait()
            return await resolve()

        async def first(address, report):
            report(200, "8", None)

        async def second(address, report):
            assert clock.now >= 8

        pending = asyncio.create_task(manager.get(URL, delayed_dns, second))
        await asyncio.wait_for(resolving.wait(), 2)
        await manager.get(URL, resolve, first)
        await manager.get(OTHER, resolve, ok)
        assert clock.now == 0
        resume.set()
        await pending
        assert clock.delays == [8]

    asyncio.run(scenario())


def test_excessive_cooldown_is_not_truncated():
    async def scenario():
        clock = Clock()
        manager = clock.coordinator(max_cooldown=10)
        send = AsyncMock(side_effect=FetchStatusError(429, "90"))
        with pytest.raises(RequestDeferred) as error:
            await manager.get(URL, resolve, send)
        assert error.value.remaining_seconds == 90
        assert error.value.status_code == 429
        clock.now = 20
        with pytest.raises(RequestDeferred):
            await manager.get(URL, resolve, send)
        assert send.await_count == 1
        clock.now = 90
        assert await manager.get(URL, resolve, ok) == "ok"

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [
    FetchStatusError(code) for code in (429, 500, 502, 503, 504)
] + [httpx.ConnectError("offline"), httpx.ReadTimeout("slow"), TimeoutError()])
def test_retry_budget_and_backoff(failure):
    clock = Clock()
    manager = clock.coordinator(retry=RetryPolicy(max_retries=3, max_delay=3))
    send = AsyncMock(side_effect=failure)
    with pytest.raises(type(failure)):
        asyncio.run(manager.get(URL, resolve, send))
    assert send.await_count == 4
    assert clock.delays == [1, 2, 3]


def test_retry_jitter_is_bounded_and_retry_after_wins():
    policy = RetryPolicy(max_delay=3, jitter_seconds=0.5)
    assert policy.delay(0, 0.5) == 1.25
    assert policy.delay(2, 1) == 3
    clock = Clock()
    send = AsyncMock(side_effect=[FetchStatusError(503, "9"), "ok"])
    assert asyncio.run(clock.coordinator().get(URL, resolve, send)) == "ok"
    assert clock.delays == [9]


@pytest.mark.parametrize("failure", [
    FetchStatusError(400), FetchStatusError(401), FetchStatusError(403), FetchStatusError(404),
    UnsafeURLError(), UnsupportedContentTypeError(), ValueError("invalid extraction"),
    ssl.SSLCertVerificationError("certificate verification failed"),
])
def test_permanent_errors_are_not_retried(failure):
    send = AsyncMock(side_effect=failure)
    with pytest.raises(type(failure)):
        asyncio.run(Clock().coordinator().get(URL, resolve, send))
    assert send.await_count == 1


def test_backoff_cancellation_and_other_domain_progress():
    async def scenario():
        waiting = asyncio.Event()

        async def pause(delay):
            waiting.set()
            await asyncio.Event().wait()

        manager = Clock().coordinator(max_concurrent=1, sleep=pause)
        send = AsyncMock(side_effect=FetchStatusError(429, "6"))
        task = asyncio.create_task(manager.get(URL, resolve, send))
        await asyncio.wait_for(waiting.wait(), 2)
        assert await asyncio.wait_for(manager.get(OTHER, resolve, ok), 2) == "ok"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert send.await_count == 1

    asyncio.run(scenario())


def test_mfnav_default_and_ceiling():
    assert RequestPolicies().for_url("https://mfnav.in/api/date/latest")[1].requests_per_window == 60
    with pytest.raises(ValueError):
        RequestPolicies({"mfnav.in": DomainPolicy(requests_per_window=121)})

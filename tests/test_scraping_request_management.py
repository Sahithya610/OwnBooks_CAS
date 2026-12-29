"""Fetcher integration with simulated DNS, HTTPX transports and monotonic time."""

import ast
import asyncio
import json
import socket
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from app.scraping.adapters import mfnav
from app.scraping.fetcher import (
    FetchStatusError, HTTPFetcher, ResponseTooLargeError, UnsafeURLError,
    UnsupportedContentTypeError,
)
from app.scraping.rate_limiter import RequestCoordinator, RequestDeferred, RetryPolicy
from app.scraping.request_policies import DomainPolicy, RequestPolicies


def reply(status=200, content=b"<p>fund</p>", media="text/html", **headers):
    return httpx.Response(
        status, headers={"Content-Type": media, **headers}, stream=httpx.ByteStream(content),
    )


def api_reply(body):
    return reply(content=json.dumps(body).encode(), media="application/json")


@pytest.fixture
def network(monkeypatch):
    calls, responses = [], []
    now = 0.0

    async def sleep(delay):
        nonlocal now
        now += delay

    def serve(request):
        assert request.method == "GET"
        assert request.url.host == "93.184.216.34"
        assert request.extensions["sni_hostname"] == request.headers["host"]
        calls.append((request.headers["host"], request.url.raw_path, now))
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    dns = AsyncMock(return_value=[
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
    ])
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", dns)
    monkeypatch.setattr(
        httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(serve),
    )
    coordinator = RequestCoordinator(
        policies=RequestPolicies(default=DomainPolicy(20, 60, 2, 1, 0)),
        retry=RetryPolicy(max_retries=2), clock=lambda: now, sleep=sleep, random_sample=lambda: 0,
    )
    return coordinator, calls, responses, dns


def test_html_and_json_share_budget_across_fetchers(network):
    coordinator, calls, responses, _ = network
    responses.extend([reply(), reply(media="application/json", content=b"{}", **{"Retry-After": "5"}), reply()])

    async def scenario():
        html = HTTPFetcher(coordinator=coordinator)
        api = HTTPFetcher(coordinator=coordinator)
        await html.fetch("https://Example.org./a")
        result = await api.fetch_json("https://example.org/b")
        assert result.status_code == 200 and result.retry_after == "5"
        await html.fetch("https://example.org/c")

    asyncio.run(scenario())
    assert [entry[2] for entry in calls] == [0, 2, 7]


def test_redirect_rechecks_destination_budget_and_dns(network):
    coordinator, calls, responses, dns = network
    responses.extend([reply(), reply(302, Location="https://other.org/final"), reply()])

    async def scenario():
        fetcher = HTTPFetcher(coordinator=coordinator)
        await fetcher.fetch("https://other.org/first")
        result = await fetcher.fetch("https://example.org/start")
        assert result.redirect_count == 1 and result.final_url == "https://other.org/final"

    asyncio.run(scenario())
    assert calls == [
        ("other.org", b"/first", 0), ("example.org", b"/start", 0),
        ("other.org", b"/final", 2),
    ]
    assert dns.await_count == 3


def test_retry_after_redirect_applies_to_new_host(network):
    coordinator, calls, responses, _ = network
    responses.extend([reply(302, Location="https://other.org/b", **{"Retry-After": "7"}), reply()])
    asyncio.run(HTTPFetcher(coordinator=coordinator).fetch("https://example.org/a"))
    assert calls[-1] == ("other.org", b"/b", 7)


def test_transport_and_status_retries_share_one_budget(network):
    coordinator, calls, responses, dns = network
    responses.extend([httpx.ConnectError("temporary"), reply(503, **{"Retry-After": "6"}), reply()])
    result = asyncio.run(HTTPFetcher(coordinator=coordinator).fetch("https://example.org/"))
    assert result.status_code == 200
    assert [entry[2] for entry in calls] == [0, 2, 8]
    assert dns.await_count == 3


def test_oversized_cooldown_stops_without_another_attempt(network):
    coordinator, calls, responses, _ = network
    responses.append(reply(429, **{"Retry-After": "3600"}))
    with pytest.raises(RequestDeferred) as error:
        asyncio.run(HTTPFetcher(coordinator=coordinator).fetch_json(mfnav.LATEST_URL))
    assert error.value.remaining_seconds == 3600
    assert len(calls) == 1


@pytest.mark.parametrize("response, error", [
    (reply(401), FetchStatusError),
    (reply(403), FetchStatusError),
    (reply(302, Location="https://169.254.169.254/"), UnsafeURLError),
    (reply(302, Location="http://example.org/unsafe"), UnsafeURLError),
    (reply(media="application/json"), UnsupportedContentTypeError),
    (reply(content=b"x" * 101), ResponseTooLargeError),
])
def test_permanent_failures_do_not_repeat(network, response, error):
    coordinator, calls, responses, _ = network
    responses.append(response)
    fetcher = HTTPFetcher(coordinator=coordinator, max_response_bytes=100)
    with pytest.raises(error):
        asyncio.run(fetcher.fetch("https://example.org/"))
    assert len(calls) == 1


def test_retry_cannot_bypass_mixed_dns_protection(network):
    coordinator, calls, responses, dns = network
    public = dns.return_value
    dns.side_effect = [public, public + [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))]]
    responses.append(reply(502))
    with pytest.raises(UnsafeURLError):
        asyncio.run(HTTPFetcher(coordinator=coordinator).fetch("https://example.org/"))
    assert dns.await_count == 2 and len(calls) == 1


def test_mfnav_pagination_uses_single_domain_window(network, monkeypatch):
    coordinator, calls, responses, _ = network
    monkeypatch.setattr(mfnav, "_PAGE_SIZE", 1)
    responses.append(api_reply({"latest_nav_date": "2026-12-18"}))
    for page in (1, 2):
        responses.append(api_reply({
            "nav_date": "2026-12-18", "page": page, "page_size": 1, "total": 2,
            "data": [{"scheme_code": page, "scheme_name": "Fund", "nav": 10}],
        }))
    batch = asyncio.run(mfnav.MFNAVProvider().collect(
        website_url=mfnav.LATEST_URL, fetcher=HTTPFetcher(coordinator=coordinator),
    ))
    assert len(batch.observations) == 2
    assert calls == [
        ("mfnav.in", b"/api/date/latest", 0),
        ("mfnav.in", b"/api/date/2026-12-18?page=1&page_size=1", 1),
        ("mfnav.in", b"/api/date/2026-12-18?page=2&page_size=1", 2),
    ]


def test_adapters_use_injected_fetcher_for_http():
    """Guard the repository boundary against adding direct HTTPX client calls."""
    directory = Path(mfnav.__file__).parent
    for source in directory.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "httpx" for alias in node.names), source
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "httpx", source

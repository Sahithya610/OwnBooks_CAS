"""Fetch bounded HTML or JSON from public HTTP(S) destinations."""

import asyncio
import codecs
import math
import socket
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from urllib.parse import urljoin, urlsplit

import httpx

from app.scraping.rate_limiter import (
    FetchError, FetchStatusError, GETCoordinator, Report, RequestCoordinator,
)
from app.scraping.urls import normalize_website_url


class FetchConnectionError(FetchError):
    """DNS, TCP, TLS or HTTP transport failed."""


class FetchTimeoutError(FetchError):
    """A socket timeout or the overall deadline expired."""


class UnsupportedContentTypeError(FetchError):
    """The response violates the requested media or encoding policy."""


class ResponseTooLargeError(FetchError):
    """The declared or streamed body exceeds the configured byte limit."""


class UnsafeURLError(FetchError):
    """URL, resolved address or redirect violates the destination policy."""


@dataclass(frozen=True, slots=True)
class FetchResult:
    """Decoded adapter input and metadata for the final response."""

    requested_url: str
    final_url: str
    status_code: int
    content_type: str
    content: str
    fetched_at: datetime
    size_bytes: int
    redirect_count: int
    retry_after: str | None = None


def _safe_url(value: str) -> str:
    try:
        url = normalize_website_url(value)
        host = urlsplit(url).hostname
    except ValueError as exc:
        raise UnsafeURLError("Invalid HTTP(S) destination") from exc

    # Single-label names can be expanded through local DNS search domains.
    if not host or ("." not in host and ":" not in host) or host.endswith(
        (".localhost", ".local", ".internal", ".localdomain", ".home.arpa",
         ".metadata.google", ".metadata.goog")
    ) or host in {"metadata.google", "metadata.goog", "instance-data.ec2.amazonaws.com"}:
        raise UnsafeURLError("Local or metadata hostnames are prohibited")
    return url


def _public_address(address: IPv4Address | IPv6Address) -> bool:
    if (
        not address.is_global or address.is_private or address.is_loopback
        or address.is_link_local or address.is_multicast or address.is_reserved
        or address.is_unspecified
    ):
        return False
    if isinstance(address, IPv4Address):
        # Azure platform virtual IP is globally numbered but host-local.
        return (
            address != IPv4Address("168.63.129.16")
            and address not in IPv4Network("192.0.0.0/24")
            and address not in IPv4Network("192.88.99.0/24")
        )
    # Exclude IPv4-mapped, translation, tunnelling and special-purpose ranges
    # even on Python versions with older ipaddress classification tables.
    return address in IPv6Network("2000::/3") and not any(
        address in network for network in (
            IPv6Network("2001::/23"), IPv6Network("2002::/16"), IPv6Network("3fff::/20"),
        )
    )


async def _resolve(host: str, port: int) -> str:
    """Reject mixed public/private answers and pin the first approved address."""
    try:
        addresses = [ip_address(host)]
    except ValueError:
        answers = await asyncio.get_running_loop().getaddrinfo(
            host + ".", port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
        )
        addresses = [ip_address(answer[4][0]) for answer in answers]
    if not addresses:
        # Treat an empty resolver answer like other DNS transport failures.
        # The public request boundary maps exhausted attempts to FetchConnectionError.
        raise socket.gaierror(socket.EAI_AGAIN, "No addresses returned for destination")
    if not all(_public_address(address) for address in addresses):
        raise UnsafeURLError("Destination resolves to a prohibited address")
    return str(addresses[0])


def _redirect(current: str, response: httpx.Response) -> str:
    locations = response.headers.get_list("location")
    if len(locations) != 1 or not locations[0].strip():
        raise UnsafeURLError("Missing or ambiguous redirect location")
    location = locations[0]
    if any(ord(char) < 33 or char == "\\" for char in location):
        raise UnsafeURLError("Invalid redirect location")
    try:
        target = _safe_url(urljoin(current, location))
    except ValueError as exc:
        raise UnsafeURLError("Malformed redirect") from exc
    if current.startswith("https:") and target.startswith("http:"):
        raise UnsafeURLError("HTTPS downgrade prohibited")
    return target


class HTTPFetcher:
    """Reusable asyncio fetcher with a single deadline across DNS and redirects."""

    def __init__(
        self,
        *,
        user_agent: str = "OwnBooks-Monitor/1.0",
        connect_timeout: float = 5.0,
        read_timeout: float = 10.0,
        total_timeout: float = 30.0,
        max_response_bytes: int = 5 * 1024 * 1024,
        max_redirects: int = 5,
        coordinator: GETCoordinator | None = None,
    ) -> None:
        if not user_agent.strip() or not user_agent.isascii() or not user_agent.isprintable():
            raise ValueError("User-Agent must contain printable ASCII")
        if any(not math.isfinite(t) or t <= 0 for t in (connect_timeout, read_timeout, total_timeout)):
            raise ValueError("Timeouts must be finite and positive")
        if type(max_response_bytes) is not int or max_response_bytes <= 0:
            raise ValueError("Response limit must be a positive integer")
        if type(max_redirects) is not int or max_redirects < 0:
            raise ValueError("Redirect limit must be a nonnegative integer")
        self._user_agent = user_agent
        self._timeout = httpx.Timeout(read_timeout, connect=connect_timeout)
        self._total_timeout = total_timeout
        self._max_bytes = max_response_bytes
        self._max_redirects = max_redirects
        self._coordinator = coordinator if coordinator is not None else RequestCoordinator()
        self._tls = ssl.create_default_context()

    async def fetch(self, website_url: str) -> FetchResult:
        """GET an HTML page using the original HTML-only media policy."""
        return await self._request(website_url, json_mode=False)

    async def fetch_json(self, website_url: str) -> FetchResult:
        """GET JSON text without converting decimal tokens through binary floats."""
        return await self._request(website_url, json_mode=True)

    async def _request(self, website_url: str, *, json_mode: bool) -> FetchResult:
        try:
            async with asyncio.timeout(self._total_timeout):
                return await self._fetch(_safe_url(website_url), json_mode=json_mode)
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise FetchTimeoutError("Website fetch timed out") from exc
        except httpx.InvalidURL as exc:
            raise UnsafeURLError("Invalid request URL") from exc
        except (OSError, httpx.TransportError) as exc:
            raise FetchConnectionError("Website connection failed") from exc

    async def _fetch(self, requested: str, *, json_mode: bool) -> FetchResult:
        current = requested
        visited: set[str] = set()
        for hop in range(self._max_redirects + 1):
            if current in visited:
                raise UnsafeURLError("Redirect loop detected")
            visited.add(current)
            parts = urlsplit(current)
            host = parts.hostname
            if not host:
                raise UnsafeURLError("Missing destination host")
            port = parts.port or (443 if parts.scheme == "https" else 80)

            async def resolve() -> str:
                async with asyncio.timeout(self._timeout.connect):
                    return await _resolve(host, port)

            async def send(address: str, report: Report) -> FetchResult | str:
                return await self._send(
                    requested, current, hop, address, report, json_mode=json_mode,
                )

            result = await self._coordinator.get(current, resolve, send)
            if isinstance(result, FetchResult):
                return result
            current = result
        raise UnsafeURLError("Redirect limit exceeded")

    async def _send(
        self, requested: str, current: str, hop: int, address: str, report: Report,
        *, json_mode: bool,
    ) -> FetchResult | str:
        """Send one pinned GET. A returned URL requires fresh admission and DNS."""
        parts = urlsplit(current)
        request = httpx.Request(
            "GET", httpx.URL(current).copy_with(host=address),
            headers={
                "Host": parts.netloc,
                "User-Agent": self._user_agent,
                "Accept": "application/json" if json_mode else "text/html, application/xhtml+xml",
                "Accept-Encoding": "identity",
            },
            extensions={"sni_hostname": parts.hostname, "timeout": self._timeout.as_dict()},
        )
        # Keep TLS identities isolated even when multiple names share an IP.
        async with httpx.AsyncHTTPTransport(verify=self._tls, trust_env=False) as transport:
            response = await transport.handle_async_request(request)
            try:
                status = response.status_code
                retry_after = response.headers.get("retry-after")
                if status in (301, 302, 303, 307, 308):
                    if json_mode:
                        raise UnsafeURLError("API redirects are prohibited")
                    if hop == self._max_redirects:
                        raise UnsafeURLError("Redirect limit exceeded")
                    destination = _redirect(current, response)
                    report(status, retry_after, destination)
                    return destination
                report(status, retry_after, None)
                if not response.is_success:
                    raise FetchStatusError(status, retry_after)
                return await self._read(response, requested, current, hop, json_mode=json_mode)
            finally:
                await response.aclose()

    async def _read(
        self, response: httpx.Response, requested: str, current: str, hop: int, *, json_mode: bool,
    ) -> FetchResult:
        types = response.headers.get_list("content-type")
        media = types[0].split(";", 1)[0].strip().lower() if len(types) == 1 else ""
        if json_mode:
            if media != "application/json":
                raise UnsupportedContentTypeError("Expected an application/json response")
        elif media not in {"text/html", "application/xhtml+xml"}:
            raise UnsupportedContentTypeError("Expected an HTML response")
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise UnsupportedContentTypeError("Compressed responses are unsupported")
        length = response.headers.get("content-length")
        if length is not None:
            if not length.isascii() or not length.isdigit():
                raise FetchConnectionError("Invalid Content-Length")
            digits = length.lstrip("0") or "0"
            if len(digits) > len(str(self._max_bytes)) or int(digits) > self._max_bytes:
                raise ResponseTooLargeError("Declared body exceeds response limit")

        body = bytearray()
        async for chunk in response.aiter_raw():
            if len(body) + len(chunk) > self._max_bytes:
                raise ResponseTooLargeError("Downloaded body exceeds response limit")
            body.extend(chunk)
        try:
            # Restrict server-selected codecs to bounded text decoders.
            encoding = codecs.lookup(response.charset_encoding or "utf-8").name
            if encoding not in {
                "ascii", "utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be",
                "iso8859-1", "cp1252", "shift_jis", "gb18030", "gbk", "big5",
            }:
                raise UnsupportedContentTypeError("Unsupported response charset")
            if json_mode and encoding not in {"utf-8", "utf-8-sig"}:
                raise UnsupportedContentTypeError("Expected UTF-8 JSON")
            content = body.decode("utf-8-sig") if json_mode else body.decode(encoding, errors="replace")
        except (LookupError, ValueError) as exc:
            raise UnsupportedContentTypeError("Invalid response encoding") from exc
        return FetchResult(
            requested_url=requested, final_url=current, status_code=response.status_code,
            content_type=media, content=content, fetched_at=datetime.now(timezone.utc),
            size_bytes=len(body), redirect_count=hop,
            retry_after=response.headers.get("retry-after"),
        )

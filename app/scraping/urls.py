"""Registry URL syntax and identity only. No DNS or HTTP lookups."""

import re
from ipaddress import IPv4Address, IPv6Address
from urllib.parse import urlsplit

import idna


def _normalize_host(host: str) -> str:
    if ":" in host:
        return str(IPv6Address(host))

    # IDNA also maps Unicode label separators before removing the root dot.
    try:
        ascii_host = idna.encode(host, uts46=True, std3_rules=True).decode("ascii")
    except idna.IDNAError as exc:
        raise ValueError("Invalid hostname") from exc
    ascii_host = ascii_host.lower().removesuffix(".")
    # Avoid ambiguous abbreviated, octal and hexadecimal IPv4 spellings.
    if re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", ascii_host.rsplit(".", 1)[-1]):
        return str(IPv4Address(ascii_host))
    return ascii_host


def normalize_website_url(value: str) -> str:
    """Preserve the supplied fund path and query, including repeated parameters."""
    if not isinstance(value, str) or re.search(r'[\s\x00-\x1f\x7f\\<>"`{}|^]', value):
        raise ValueError("Invalid URL characters")
    if re.search(r"%(?![0-9A-Fa-f]{2})", value):
        raise ValueError("Invalid percent encoding")

    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("An HTTP or HTTPS URL with a hostname is required")
    if "@" in parts.netloc or "%" in parts.netloc:
        raise ValueError("Credentials and encoded hosts are unsupported")
    if not re.fullmatch(r"(?:\[[0-9a-fA-F:.]+\]|[^:\[\]]+)(?::[0-9]+)?", parts.netloc):
        raise ValueError("Invalid host or port")

    host = _normalize_host(parts.hostname)
    authority = f"[{host}]" if ":" in host else host
    port = parts.port  # urlsplit rejects out-of-range ports on access.
    if port == 0:
        raise ValueError("Invalid port")
    if port is not None and port != {"http": 80, "https": 443}[parts.scheme]:
        authority += f":{port}"
    return parts._replace(netloc=authority, fragment="").geturl()


def extract_domain(value: str) -> str:
    """Keep www and other subdomains distinct. IP literals stay IP addresses."""
    return urlsplit(normalize_website_url(value)).hostname

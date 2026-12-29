"""Application request budgets. Keys are complete hostnames, never URL prefixes."""

from collections.abc import Mapping
from dataclasses import dataclass
import math

from app.scraping.urls import extract_domain


@dataclass(frozen=True)
class DomainPolicy:
    requests_per_window: int = 20
    window_seconds: float = 60
    min_interval_seconds: float = 3
    max_concurrent_requests: int = 1
    jitter_seconds: float = 0.25

    def __post_init__(self) -> None:
        for n in (self.requests_per_window, self.max_concurrent_requests):
            if type(n) is not int or n < 1:
                raise ValueError("Request and concurrency limits must be positive integers")
        for seconds in (self.window_seconds, self.min_interval_seconds, self.jitter_seconds):
            if not math.isfinite(seconds) or seconds < 0:
                raise ValueError("Timing values must be finite and nonnegative")
        if self.window_seconds == 0:
            raise ValueError("Rate window must be positive")


def _domain(key: str) -> str:
    if any(c in key for c in "/?#@"):
        raise ValueError("Expected a hostname, not a URL")
    if ":" in key and not key.startswith("["):
        key = f"[{key}]"
    return extract_domain(f"https://{key}")


class RequestPolicies:
    """Normalize injected overrides and map explicit aliases to one budget."""

    def __init__(
        self,
        domains: Mapping[str, DomainPolicy] | None = None,
        *,
        default: DomainPolicy = DomainPolicy(),
        groups: Mapping[str, str] | None = None,
    ):
        self.default = default
        self._groups = {_domain(k): _domain(v) for k, v in (groups or {}).items()}
        if set(self._groups) & set(self._groups.values()):
            raise ValueError("Domain aliases must point directly to a canonical hostname")
        self._domains = {_domain(k): v for k, v in (domains or {}).items()}
        if set(self._groups) & self._domains.keys():
            raise ValueError("Configure the policy on the canonical hostname")

        # Keep provider-specific ceilings out of admission and retry logic.
        key = self._groups.get("mfnav.in", "mfnav.in")
        policy = self._domains.setdefault(key, DomainPolicy(
            requests_per_window=60, min_interval_seconds=1, max_concurrent_requests=2,
        ))
        if policy.window_seconds != 60 or policy.requests_per_window > 120:
            raise ValueError("MFNAV requires a 60-second window with at most 120 requests")

    def for_url(self, url: str) -> tuple[str, DomainPolicy]:
        host = extract_domain(url)
        key = self._groups.get(host, host)
        return key, self._domains.get(key, self.default)

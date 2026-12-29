# Scraping request management

Create one coordinator per application event loop and inject it into every
fetcher on that loop. Reuse the same fetcher for workers whenever possible.
Each standalone `HTTPFetcher()` creates its own budget for compatibility.

```python
from app.scraping.fetcher import HTTPFetcher
from app.scraping.rate_limiter import RequestCoordinator, RetryPolicy
from app.scraping.request_policies import DomainPolicy, RequestPolicies

policies = RequestPolicies(
    domains={
        "mfnav.in": DomainPolicy(
            requests_per_window=60, window_seconds=60,
            min_interval_seconds=1, max_concurrent_requests=2,
            jitter_seconds=0.25,
        ),
        "example-amc.com": DomainPolicy(
            requests_per_window=30, min_interval_seconds=2,
            max_concurrent_requests=1,
        ),
    },
    groups={"nav.example-amc.com": "example-amc.com"},
)
coordinator = RequestCoordinator(
    max_concurrent=16, policies=policies, max_cooldown=20,
    retry=RetryPolicy(max_retries=2, initial_delay=1, multiplier=2,
                      max_delay=15, jitter_seconds=0.25),
)
fetcher = HTTPFetcher(coordinator=coordinator, total_timeout=30)
```

## Admission

The global default is 16 simultaneous operations including DNS, transport
and body streaming. Unknown hosts get 20 starts per rolling 60 seconds,
at least three seconds apart and one concurrent operation. These are starting
values for tuning. The MFNAV default is 60 per rolling minute, one second
apart and two concurrent operations. Configuration rejects more than 120
per 60 seconds for its canonical budget.

Keys use the registry's normalized host, ignoring path, query, scheme and port.
Subdomains are independent unless explicitly grouped. To add a provider,
add its host policy and point any aliases directly to that host. Use the
injected fetcher's `fetch` or `fetch_json` in provider code. An offline test
guards against direct HTTPX imports in adapters. Only load trusted providers.

The coordinator samples a nonnegative startup offset and adds 0 through
`jitter_seconds` to each minimum interval. It rechecks deadlines after
queueing and DNS. No semaphore is held during timed waits. Each retry,
HTML redirect hop and JSON page goes through the same admission process.
JSON redirects remain prohibited. Each retry repeats DNS validation.

## Retry behavior

Only `RequestCoordinator.get` retries. Each GET hop allows one initial attempt
plus at most `max_retries` extra attempts for connection/network errors,
temporary timeouts and HTTP 429, 500, 502, 503 or 504. TLS verification errors,
unsafe URLs, other status errors, content rejection and extraction errors
are not retried. Backoff is shared by the domain, including after exhaustion.
For zero-based retry n the delay is the lesser of `max_delay` and
`initial_delay * multiplier ** n + additive jitter`.

Valid Retry-After seconds or HTTP dates set a shared monotonic deadline as
soon as headers arrive. The longest applicable delay wins. Redirect cooldowns
also apply to the next host. Invalid values fall back to ordinary policy.
Already in-flight requests cannot be recalled. A remaining provider delay
above `max_cooldown` raises `RequestDeferred` on admission and keeps the full
deadline. Extremely large delays (over 15 significant digits) block that
budget for the coordinator's lifetime. The fetcher's overall timeout includes
queueing, waits and all redirect hops. Expiration or cancellation stops the
operation without clearing domain state. The worker reports a deferral as a
failed attempt with the available status code. No rescheduling occurs here.

## Deployment limits

State is in memory per coordinator and resets on process restart. Independent
coordinators, event loops, hosts and processes cannot enforce one IP-wide
budget together. Use a single outbound owner for a shared IP, or replace the
injected `GETCoordinator` with a shared implementation before scaling out.
Account for other traffic using that IP. The limiter bounds active requests,
not the number of tasks a future scheduler may enqueue.

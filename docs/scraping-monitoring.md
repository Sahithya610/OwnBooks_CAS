# Standalone scraping operations

| Local entry point | Swagger | Operations |
| --- | --- | --- |
| `app.main:app` | http://127.0.0.1:8000/docs | CAS and Website Registry |
| `app.api.scraping_monitoring:app` | http://127.0.0.1:8010/docs | Website Registry and Scraping monitoring |

The standalone application uses the existing scraping feature gate and guarded scraping sessions.
It imports no CAS application or CAS session and starts no scheduler. Keep it on
a trusted interface. Both router mounts default to denied access. Install the
[trusted PMS authorization dependency](PMS_INTEGRATION_GUIDE.md#scraping-authorization)
before using the protected examples below. Without it all registry and monitoring
requests receive 401. Only GET /health is a public scraping liveness probe.
Docker maps the monitoring application to port 8001. The examples below use
port 8010 for the separate local process.

## Configuration

Use the existing scraping process environment described in
[scraping deployment](scraping-deployment.md). Enable `SCRAPING_ENABLED` for the
API. The test profile uses the dedicated non-superuser role. Never print the
environment or put secrets into monitoring query parameters.

From the repository root in the configured PowerShell session, start the
standalone application independently of the CAS server.

```powershell
$env:SCRAPING_ENABLED = 'true'
.\.venv\Scripts\python.exe -m uvicorn app.api.scraping_monitoring:app --host 127.0.0.1 --port 8010
```

Both applications expose GET and POST on `/scraping/targets`, GET and PUT on
`/scraping/targets/{id}`, and PATCH on `/scraping/targets/{id}/status`.
Registry writes affect the same targets when both processes use the same
scraping database. Limit access to trusted operators.

For live process metrics supply `SCRAPING_MONITOR_DIR` to both the standalone
scheduler and API. Use the same existing absolute private local directory,
writable only by the trusted scheduler and readable by the API. Keep separate
directories per environment. The API never creates it. The scheduler publishes
one bounded JSON file per configured database destination, with an atomic file
replacement about every five seconds and at orderly exit. No raw errors,
credentials, lease tokens, individual fund values or URLs are exported there.
An absent setting disables publication. Use a local disk, not a remote share.

The snapshot is for visibility only. Ownership always belongs to the original
guard session. Monitoring performs no additional guard queries or locking.
Samples are best effort and can lag during takeover. A missing file in a
configured directory means no start has been observed there. Unknown, unreadable
or unconfigured telemetry is UNAVAILABLE. After 20 seconds without a fresh live
sample or ownership verification, state becomes UNRESPONSIVE and live counters
are withheld. A hard kill and an inaccessible writer cannot be distinguished.
A caught service failure is UNEXPECTED_TERMINATION. A clean shutdown is STOPPED
and a detected guard loss is OWNERSHIP_LOST. Terminal states are last-known
observations. Monitor and scheduler hosts must have synchronized clocks.

## NAV calendars

Supply `SCRAPING_NAV_POLICIES` as JSON keyed by the exact stored source name.
The following is synthetic fixture data, not a provider schedule.

```json
{
  "ExampleFeed": {
    "timezone": "Asia/Kolkata",
    "publication": "20:00",
    "grace_minutes": 90,
    "stale_days": 3,
    "valid_from": "2026-12-01",
    "valid_through": "2026-12-31",
    "holidays": ["2026-12-25"],
    "expected_funds": {"demo-1": "Example scheme"}
  }
}
```

Use a reviewed calendar covering all holidays and the stale lookback.
`expected_funds` is optional and supplements observed schemes with instruments
that have never arrived. The small supplemental list is limited to 200 total
entries across 32 policies. There is no such limit on observed funds.
An invalid policy fails the NAV report. Outside supported calendar dates,
observed prices are AVAILABLE without an inferred deadline. Never-observed
watchlist entries with no supported deadline have null freshness and contribute
to UNAVAILABLE in the overview.

Fund identity is (source_name, source_identifier). The latest valuation date
wins, then the latest retrieval timestamp and UUID. Previous date means the
previous distinct valuation date. History preserves every retrieval and
the count includes duplicates. An equal price on a new date is a new update.

* RECENT means current through the latest due market day, including early
  publication. A future valuation date is reported as AVAILABLE for review.
* NOT_YET_EXPECTED applies before today's cutoff when the prior day is covered.
* DELAYED means the due observation has not arrived within the grace interval
  following the publication cutoff.
* MISSING means it is still absent after grace, including watchlisted instruments.
* STALE takes priority for a known valuation at least stale_days trading days
  behind the due date. Weekends and the configured holidays do not advance it.

The calendar models same-day publication. Configure no policy where this model
does not apply. Never infer valuation or publication time from retrieval time.

## GET reports

The standalone application exposes the following read-only monitoring operations.
The following list replaces the previous overview, nested detail and NAV paths.
There are no compatibility aliases.

| GET path | Response |
| --- | --- |
| `/scraping/health` | Database, scheduler, worker capacity, expired leases and missing heartbeats |
| `/scraping/monitoring` | Current targets, job totals, per-website reliability, NAV counts, scheduler, worker summary, providers and activity |
| `/scraping/monitoring/{resource}` | Targets, runs, analytics, NAV, scheduler, workers or providers |
| `/scraping/monitoring/schemes` and `/scraping/monitoring/schemes/{source_identifier}` | Scheme inventory and detail |
| `/scraping/monitoring/amcs` and `/scraping/monitoring/amcs/{amc_name}` | Provider fund houses and detail |
| `/scraping/monitoring/data-quality` | Metadata coverage, NAV integrity and paged review groups |
| `/scraping/monitoring/metadata-syncs` | Synchronization history, newest start first with descending UUID as tie-breaker |

Use `metadata-syncs?source_name=MFNAV&page_size=1` for the latest attempt.
Optional exact filters are `source_name` and `status` (RUNNING, SUCCESS, PARTIAL,
FAILED). The inclusive `start_date` and `end_date` apply to the UTC start day.
Use `page` and `page_size` (defaults 1 and 20, maximum size 100). Duration
is elapsed seconds or null for a running attempt. The report includes all five
counters. Only known failure labels and aggregate reason counts are shown.
Unrecognized error summaries return `[redacted]`. Individual unresolved codes
are not stored in this history.

Health takes no filters. A reachable database with unverified scheduler
telemetry returns degraded (503). Missing database access returns unavailable
(503). A healthy response (200) requires RUNNING, verified ownership, a positive
backend PID and fresh sample and verification timestamps. Ownership and PID
are null for UNAVAILABLE, NOT_STARTED or UNRESPONSIVE telemetry. A reported
failure remains distinct from a scheduler that has never published.

Lists take `page` (default 1) and `page_size` (1–100, default 20).
Use `period=24h`, `7d`, `30d`, or `all` (default through now) on run lists,
analytics and overview. Custom windows use timezone-aware `start` inclusive
and `end` exclusive. Supply both and omit period or use `period=custom`.

Overview applies pagination independently to reliability and providers.
`domain` filters provider counters and `source_name` filters NAV counts.
Target totals remain global. Retry volume and percentages are in `executions`.
Current suspension counts are in `targets`. Scheduler-lifetime retries and
circuit openings are in `process_activity`. Missing provider counters are null
in the overview. Provider detail also includes a separately paginated
`persisted_nav` breakdown by source across retained successful collections.
The optional domain filter uses the target's current domain. The two maxima
are independent. Scope `scheduler_process` applies only to the `providers`
HTTP counters, which stay null without telemetry. Detail returns 503 when
both telemetry and matching persisted NAV data are absent.
See [manual MFNAV collection](mfnav-collection.md).

### Resource selection

Append one resource to `/scraping/monitoring/`. Unknown resources and missing
individual records return 404. Unsupported, blank, repeated or incompatible
filters return 422. Use only the listed filters plus pagination on lists.

| Resource | Supported queries |
| --- | --- |
| `targets` | List by `domain` or `is_active`. Use `?target_id=<uuid>` alone for one website. |
| `runs` | Filter by period, `status`, `target_id`, `origin` or `scheduled_retries=true`. Use `?run_id=<uuid>` alone for one run. |
| `analytics` | Website reliability by period, optionally filtered by `target_id`. |
| `nav` | Latest valuations, history or freshness using the rules below. |
| `amcs` | Paginated scheme counts by source and exact reported fund house. Optional `source_name`. Excludes null AMC names. |
| `scheduler` | Current scheduler and lifetime job totals. No filters. |
| `workers` | Current scheduled leases, consumer capacity and process activity. Pagination only. |
| `providers` | Canonical hostname counters, optional `domain`. |

For website history use `runs?target_id=<uuid>`. For example, add
`&status=FAILED` to see failures. Scheduled retries require pending scheduled
runs. Origins are SCHEDULED, MANUAL and LEGACY.

Both NAV views include nullable current scheme metadata. The exact `amc_name`
filter uses the current provider label, including on historical observations.
An unfiltered request retains observations without metadata. The original
`fund_name` always comes from the observation. See [enrichment](mfnav-collection.md).

The path already selects `nav`. Clients may also send one matching `resource=nav`.
For example, `nav?view=latest&page=1&page_size=5` and
`nav?resource=nav&view=latest&page=1&page_size=5` are equivalent.
NAV supports `period=24h|7d|30d|all` or paired timezone-aware `start` and `end`
with optional `period=custom`. Bounded windows select UTC valuation dates
touched by the interval (end exclusive), intersected with any explicit date
limits. Use `as_of_date` separately from bounded windows.

NAV accepts `amc_name`, `source_name`, `source_identifier`, `start_date` and `end_date`
(inclusive). The default is latest per fund. Providing both identity fields
selects history unless a freshness status, as-of date or explicit view is supplied.

* `nav?source_name=MFNAV&source_identifier=123456` returns all fund observations.
* `nav?view=history` returns paginated history including repeated snapshots.
* `nav?view=latest` returns the latest values with freshness classifications.
* `nav?status=DELAYED` filters current classifications. Other choices are
  AVAILABLE, RECENT, MISSING, STALE and NOT_YET_EXPECTED. History rejects status.

Latest lists filter the latest date after ranking. History filters individual
rows. Overview filters the latest valuation by the UTC dates touched by an
explicit report window. Undated watchlist entries appear only without date
bounds. Live state, suspensions, consecutive failures and process counters are
current snapshots, independent of the reporting window.

## Scheme and NAV queries

Use the standalone app on port 8010. List pages start at 1, default to 20
items and accept at most 100. Provider and scheme code are exact strings.
Use `source_name` on scheme and AMC details to resolve a 409 ambiguity.
An absent detail returns 404. An empty page retains the filtered total.

* `schemes` reads only fund_schemes. Use `search` for a literal case-insensitive
  substring of the scheme name, `source_name` and `source_identifier` for identity,
  and case-insensitive equality for `isin`, `amc_name`, `category` and `sub_category`.
  Sort by `scheme_name` (default), `amc_name`, `category` or `source_identifier`
  with `sort_by` and `sort_order=asc|desc`. Provider and code resolve ties.
* `nav?granularity=raw` includes every successful observation. Use
  `granularity=daily` for one per provider, code and valuation date. Both
  imply history. The greatest scraped_at, then greatest observation UUID,
  selects the canonical row. The successful-run composite FK enforces provenance.
* `nav?view=latest` uses the two newest distinct canonical dates. The signed
  absolute change is current minus previous. The percentage is that difference
  times 100 divided by previous, rounded half-even to six decimal places.
  Missing previous prices yield two null changes. Previous zero yields a null
  percentage. Current zero after a positive price yields -100%. Decimal values
  serialize as strings. Price changes exclude distributions and investor cash
  flows and cannot measure total investment returns.
* `nav?source_name=MFNAV&as_of_date=2026-12-28` restricts valuation dates
  before ranking. Check current_observation_date and exact_match. No earlier
  observation means no row. This can include later corrections retrieved for
  that valuation date. Do not combine with history, granularity, ranges or
  freshness status. The lookup uses current metadata and no live watchlist.

## AMC metrics and quality

`amcs` groups by provider and exact nonblank AMC spelling. It accepts
`source_name`, case-insensitive `amc_name`, literal substring `search`,
`sort_order` and `sort_by=amc_name|schemes|nav_observations|latest_observation_date`.
Distribution uses all schemes in provider scope before AMC filtering, including
unknown houses. Metadata completeness requires all five nonblank labels
(scheme, AMC, ISIN, category and subcategory). Counts include schemes without
prices. URL-encode the exact AMC label for detail. Use page for associated
schemes and category_page for the category breakdown. Both use page_size.

`data-quality` evaluates the whole inventory. Page and page_size bound the
duplicate ISIN and AMC spelling groups. Missing includes null and whitespace,
while blank counts only non-null whitespace or empty strings. Coverage uses
all schemes for metadata and all raw observations for linkage. Empty denominators
return null. Repeated trimmed, uppercased ISINs may occur within and across
houses simultaneously. Unknown houses are counted separately. Case, spacing
and punctuation variants are review candidates with representative labels.
No automatic merge or composite score is applied.

For each provider, scheme and valuation date, k distinct run IDs contribute
k minus one expected repeat retrievals. Additional rows in those same runs
are possible snapshot duplicates. Neither establishes corruption. Negative or
nonfinite NAVs, invalid run links and duplicate provider keys trigger an
integrity indicator. Failed run counts cover all retained scraping jobs.

## Measurement contracts

* One stored run is one job. Attempts equal started runs plus job retries.
  Success and failure percentages use SUCCESS + FAILED only. Empty denominators
  produce null. SKIPPED, RATE_LIMITED and unfinished runs remain separate.
  Duration spans first start to completion, including retry waits, for completed
  successes and failures with valid timestamps. Group by scheduled time and
  include all origins unless filtered. Initial pending runs are not attempts.
* Lease rows use the existing pseudonymized worker ID. One worker instance
  serves multiple consumers. Busy and idle refer to consumer tasks. Missing
  heartbeat means two intervals elapsed. Long means longer than one initial
  lease, even with renewals. A lengthy finalization can explain a heartbeat
  warning. Expiration uses the actual durable deadline. Database rows remain
  available even if a scheduler sample is unavailable.
* Health requires an owned recent guard sample, full consumer capacity, a
  successful recent recovery scan and no expired or heartbeat-overdue leases.
  The recovery allowance is twice the scan interval plus 20 seconds.
* Activity counts observed scheduler-lifetime events, including committed retry
  claims, interruptions, stale write attempts, recoveries and circuit openings.
  Restart resets counters. Historical circuit openings cannot be reconstructed
  from current target state, so the period value is null.
* HTTP counters measure actual send calls by canonical provider domain.
  Successful sends include accepted redirect hops. Failed sends include response
  validation errors. Cancellation is separate. Average duration covers finished
  send calls, excluding queueing and DNS. Retry-After seconds are cumulative
  advertised delays, not time slept. Unbounded delays use null seconds with
  cooldown_active set. Deferrals before sending do not add requests.
* Logs use the existing scraping recovery logger. HTTP sends and lease renewals
  use DEBUG. Committed transitions use INFO or WARNING. Stored exception text
  is never returned. Diagnostics render a controlled category and HTTP code.

## Manual checks

Run from the repository root with the shared CAS fixtures disabled.

```powershell
.\.venv\Scripts\python.exe -m pytest --noconftest -q -x tests/test_scraping_monitoring.py tests/test_scraping_telemetry.py
```

The optional PostgreSQL report smoke test requires the dedicated test settings,
SCRAPING_ENABLED=true and SCRAPING_PG_RUNTIME_TESTS=1. Use a quiet test database
for inventory comparisons. Neither global recovery nor termination is required.

```powershell
.\.venv\Scripts\python.exe -m pytest --noconftest -q -rs -x tests/test_scraping_monitoring_postgres.py
```

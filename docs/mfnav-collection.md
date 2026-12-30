# Collect the published MFNAV snapshot

Use the repository root and the project virtual environment. Confirm permission
to use the provider's bulk feed under its current terms. Leave the scheduler
off and run one collection at a time. The CLI requires the dedicated runtime
role on ownbooks_scraping_test and the metadata sync revision e5af102b3c64.
It runs the read-only recovery audit before either operation. It creates no tables.

## Reported zero NAV

A segregated portfolio can have a published zero valuation following a credit
event. The reported example is MFNAV scheme 148234, UTI Credit Risk Fund
(Segregated - 06032020), Regular, Annual Dividend, associated with the Yes Bank
credit event. Its reported 0.0000 is an observation worth retaining in history.

The rule applies to all schemes. An explicit finite zero is accepted with the
same date, source and precision checks as a positive price. Missing, null,
negative and nonfinite prices still reject the entire collection. Never infer
a zero from a missing price or infer a scheme's status from its price alone.

## PowerShell

Enter the dedicated password at the local prompt. Stop on any failed step.

```powershell
& .\scripts\Set-ScrapingTestEnvironment.ps1
$env:SCRAPING_ENABLED = 'true'
.\.venv\Scripts\python.exe -m app.scraping.collect_nav --provider mfnav --register-only
.\.venv\Scripts\python.exe -m app.scraping.collect_nav --provider mfnav
```

Registration uses the same registry service as POST /scraping/targets.
It reuses an existing exact URL and does not reactivate targets. The separate
adapter registry binds https://mfnav.in/api/date/latest to MFNAVProvider.
A home page or a company name alone cannot select this feed.

Save the printed run ID. Each collection starts a new MANUAL run. The summary
counts distinct scheme codes and all committed rows for this run. A repeated
collection can legitimately add identical prices on the same valuation date.
Avoid automatic retries after an interruption or readback error. Inspect runs
first. Manual jobs do not receive scheduled lease recovery. These retained
rows can disqualify the database from tests requiring an empty database.

## Synchronize schemes

After the reviewed migration and runtime permissions are in place, use the
same configured shell. No new NAV collection is required for existing codes.

```powershell
.\.venv\Scripts\python.exe -m app.scraping.enrich_schemes
```

The command uses the latest complete daily feed, with no per-scheme requests.
It writes fund_schemes and metadata_syncs only. New valid provider codes
can enter the inventory before their first persisted price. It uses the
provider's fund_house verbatim apart from surrounding whitespace and treats
blank or placeholder values as absent. It never infers AMC identity from names.
Review the unresolved list for historical codes absent today, conflicts,
older snapshots or incomplete metadata. Duplicate identical metadata collapses
to one candidate. Conflicting rows never replace existing metadata.

Exit 0 means no unresolved codes. Exit 2 means the transaction
committed with unresolved codes. Missing fund houses prevent that row's update.
Previously known fields survive missing values. Exit 1
means the operation could not be confirmed. Inspect state before retrying.
Unchanged metadata keeps its timestamps. metadata_fetched_at records the page
retrieval time of the last material change. Different verified ISINs and
conflicting category aliases require review. Absent codes remain intact.

### Scheduled refresh

Automatic refresh defaults off. After migration and grants, configure only
the standalone scheduler with SCRAPING_METADATA_SYNC_ENABLED=true and
optionally SCRAPING_METADATA_SYNC_INTERVAL_HOURS (1 through 8760, default 24).
The first validated latest-date feed after the interval triggers a refresh.
An explicit historical date never triggers it. No extra HTTP calls, job
slots or ownership elections are needed. If collection is unavailable,
refresh waits for the next valid feed. Metadata may commit independently
of price persistence. The CLI remains the manual operator trigger. Avoid
running it alongside collection because HTTP budgets are process-local.

One background task at a time uses the existing scraping session factory.
The manual and automatic paths take the same nonblocking transaction advisory
lock. A short second transaction records RUNNING and reconciles abandoned
attempts. Metadata and SUCCESS or PARTIAL commit together. Both outcomes
start the interval. FAILED attempts can retry on the next feed. A crash
can leave RUNNING until the next admitted attempt. Review metadata_syncs
for timings, counts and reason summaries. The CLI lists individual unresolved
codes. No public write endpoint is exposed.

Use `/scraping/monitoring/amcs?source_name=MFNAV` for provider-reported names
and counts, then pass an exact URL-encoded `amc_name` to the NAV report.
These are current labels, not historical AMC ownership or verified legal names.

## Inspect in pgAdmin

Connect only to ownbooks_scraping_test. Paste the printed run UUID in place
of the placeholder. Review the run and its rows together, including failures.

```sql
SELECT current_database();
```

Continue only if the result is exactly ownbooks_scraping_test.

```sql
SELECT r.id, r.execution_origin, r.status, r.response_code,
       count(n.id) OVER () AS observations, n.source_name, n.source_identifier,
       n.fund_name, n.observation_date, n.closing_nav, n.scraped_at
FROM public.scrape_runs r
LEFT JOIN public.nav_observations n ON n.scrape_run_id = r.id
WHERE r.id = '<run UUID>'::uuid AND r.execution_origin = 'MANUAL'
ORDER BY n.source_identifier, n.id
LIMIT 20;
```

## Show the results

Start the standalone scraping API in the configured shell. Its Swagger page
includes registry writes and read-only monitoring. The separate CAS application
on port 8000 is optional for this demonstration.

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.api.scraping_monitoring:app --host 127.0.0.1 --port 8010
```

Open http://127.0.0.1:8010/docs or use a second PowerShell window.

```powershell
$m = 'http://127.0.0.1:8010/scraping/monitoring'
Invoke-RestMethod "$m" | ConvertTo-Json -Depth 8
(Invoke-RestMethod "$m/runs?origin=MANUAL").items
$runId = Read-Host 'Printed run UUID'
Invoke-RestMethod "$m/runs?run_id=$runId"
(Invoke-RestMethod "$m/providers?domain=mfnav.in").persisted_nav.items
$latest = Invoke-RestMethod "$m/nav?source_name=MFNAV&view=latest"
$latest.items
$code = ($latest.items | Where-Object { $_.observation_count -gt 0 } | Select-Object -First 1).source_identifier
if ($code) {
    (Invoke-RestMethod "$m/nav?source_name=MFNAV&source_identifier=$code&view=history").items
}
```

For a manager, show the run ID, then select a scheme and compare its history
with the stored rows. The provider's latest_nav_date selects the dated pages.
Each scheme_code identifies a scheme, scheme_name supplies its name and nav
supplies its published price. observation_date is the validated nav_date.
scraped_at is when OwnBooks retrieved that page. The CLI shows the latest
retrieval time. No source update timestamp is inferred. Prices retain exact
decimal precision within NUMERIC(24,10).

The provider report counts retained successful collections across all dates.
Scheduler request counters can be null and health degraded with no scheduler.
A successful collection confirms the reported snapshot passed validation.
It cannot establish that the provider published every expected scheme.
Invalid prices, inconsistent pagination or failed requests prevent partial
publication. The existing adapter limits collection to 20 pages of 10,000
rows with the fetcher's 5 MiB limit per response. Check run history after
a failure. Do not substitute missing values or bypass the HTTP safety policy.

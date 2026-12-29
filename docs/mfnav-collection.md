# Collect the published MFNAV snapshot

Use the repository root and the project virtual environment. Confirm permission
to use the provider's bulk feed under its current terms. Leave the scheduler
off and run one collection at a time. The CLI requires the dedicated runtime
role on ownbooks_scraping_test and the scheme metadata revision d49e0f1a2b53.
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

## Enrich existing schemes

After the reviewed migration and runtime permissions are in place, use the
same configured shell. No new NAV collection is required for existing codes.

```powershell
.\.venv\Scripts\python.exe -m app.scraping.enrich_schemes
```

The command uses the latest complete daily feed, with no per-scheme requests.
It only writes fund_schemes for MFNAV codes already observed. It uses the
provider's fund_house verbatim apart from surrounding whitespace and treats
blank or placeholder values as absent. It never infers AMC identity from names.
Review the unresolved list for historical codes absent today, conflicts,
older snapshots or incomplete metadata. Duplicate identical metadata collapses
to one candidate. Conflicting rows never replace existing metadata.

Exit 0 means no unresolved observed codes. Exit 2 means the transaction
committed with unresolved codes. Missing fund houses can still produce partial
metadata with null AMC. Previously known fields survive missing values. Exit 1
means the operation could not be confirmed. Inspect state before retrying.
Unchanged metadata keeps its timestamps. metadata_fetched_at records the page
retrieval time of the last material change. Run enrichment again after new
schemes appear. This is a manual operation independent of the scheduler.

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

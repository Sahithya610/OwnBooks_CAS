# OwnBooks CAS — Deployment and Operator Guide

This guide covers the configuration, identity, and persistence behaviour an
operator needs when deploying the OwnBooks CAS microservice. It applies to
the FastAPI application in `app/main.py`, orchestrated through
`app/services/application_service.py`.

All configuration is read from environment variables (or a `.env` file in the
working directory). Never commit real secrets; examples below use placeholder
values only.

## 1. Operating modes

### CSV-only deployment (no database)

The application can start and process uploads using only the bundled sample
reference CSV. No `DATABASE_URL` is required: database modules are imported
lazily, only when database-backed functionality is requested.

```env
# .env — CSV-only example (no DATABASE_URL needed)
PERSISTENT_UPLOADS_ENABLED=false
# ARBITRAGE_REFERENCE_SOURCE is intentionally unset for CSV-only mode.
```

Behaviour:

- `POST /reports/upload` processes documents directly and
  returns responses immediately; nothing is persisted.
- `/ready` checks the CSV reference data and the scheduler.
- Missing database configuration is harmless in this mode because nothing
  database-backed is initialised.

### Database-backed deployment

Database-backed reference (NAV) data and persistent upload processing require
a SQLAlchemy `DATABASE_URL`:

```env
# .env — database-backed example (placeholders only)
DATABASE_URL=postgresql+psycopg://user:password@db-host:5432/ownbooks
ARBITRAGE_REFERENCE_SOURCE=provider-a
PERSISTENT_UPLOADS_ENABLED=true
```

- `DATABASE_URL` is consumed by `app/db/session.py` the first time a database
  feature (reference provider, job store, persistence) is used.
- `ARBITRAGE_REFERENCE_SOURCE` selects the database reference source. It must
  be a nonempty string when set; leaving it unset means CSV reference data.
- `PERSISTENT_UPLOADS_ENABLED=true` switches uploads to durable job
  processing through `DatabaseJobStore`, including holdings/transaction
  persistence, hashed folio identity, and historical comparison.

### Local and Docker database connections

For a host process use the local server address and port. Inside the supplied
Compose network use `db:5432`. The API container receives `DATABASE_URL` but
the supplied Compose configuration does not forward the two opt-in settings.
Pass them through a deployment override if required. Install the host identity
integration before enabling persistence. Apply migrations to the intended
database and run the release checks below. A healthy PostgreSQL container
alone cannot verify identity, migrations or report writes.

### Local synthetic uploads with Uvicorn

For development only, use a migrated local PostgreSQL database, set
`PERSISTENT_UPLOADS_ENABLED=true` in the ignored local `.env`, and run from
the repository root. Check the database target before writing. A shell
`DATABASE_URL` overrides the dotenv setting.

```powershell
.\.venv\Scripts\python.exe -m alembic current
.\.venv\Scripts\python.exe -m alembic heads
.\.venv\Scripts\python.exe -m scripts.run_local_cas --synthetic-account A
```

Open http://127.0.0.1:8010/docs or run in a second PowerShell window:

```powershell
curl.exe -sS -F "file=@data/synthetic_cas/cas_demo.pdf" http://127.0.0.1:8010/reports/upload
curl.exe -sS -F "file=@data/synthetic_cas/cas_opening_balance.pdf" http://127.0.0.1:8010/reports/upload
```

The launcher binds to loopback with proxy headers disabled and accepts
unchanged synthetic fixture names and contents only. The operator selects
`LOCAL-SYNTHETIC-A` or `LOCAL-SYNTHETIC-B` at startup. Stop with Ctrl+C and
restart with `--synthetic-account B` to test isolation. Never expose this
launcher through a reverse proxy or use it with real documents. It provides
no user authentication. Starting `app.main:app` directly still requires a
trusted identity integration for persistence. To restore direct processing,
set the flag to false and restart the normal application.

Use these read-only queries in the local development database. A successful
retry clears `PERSISTENCE_FAILED`. Recovery diagnostics such as
`STALE_JOB_RECOVERED` remain available. Use job status for the outcome.

```sql
SELECT current_database(), inet_server_port(), version_num FROM alembic_version;

SELECT r.received_at, r.investor_ref, r.filename, r.id AS report_id,
       j.id AS processing_id, j.status, j.attempts, j.error_code,
       s.id AS result_id,
       s.result_json #>> '{historical_changes,status}' AS history,
       s.result_json #>> '{historical_changes,previous_report_id}' AS previous_report_id,
       (SELECT count(*) FROM holdings h WHERE h.report_id = r.id) AS holdings,
       (SELECT count(*) FROM transactions t
        JOIN holdings h ON h.id = t.holding_id
        WHERE h.report_id = r.id) AS transactions
FROM reports r
JOIN jobs j ON j.report_id = r.id
LEFT JOIN results s ON s.job_id = j.id
WHERE r.investor_ref IN ('LOCAL-SYNTHETIC-A', 'LOCAL-SYNTHETIC-B')
ORDER BY r.received_at, r.id;
```

### Controlled failure when database mode is requested without configuration

If database mode is requested (`ARBITRAGE_REFERENCE_SOURCE` or
`PERSISTENT_UPLOADS_ENABLED=true`) but the database cannot be configured or
reached, the application fails closed with mapped 503 responses
("Fund reference data is unavailable or invalid" or "Persistent CAS
processing is unavailable"). It never silently falls back to CSV reference
data when a database source was explicitly requested.

## 2. `PERSISTENT_UPLOADS_ENABLED`

- Default: `false` (opt-in). With `false`, uploads are processed directly and
  no jobs, reports, holdings, transactions, or results are written.
- With `true`, every upload is submitted as an idempotent durable job:
  duplicate submissions reuse the completed job without reprocessing,
  concurrent duplicates return HTTP 409, and persisted results carry
  historical comparison (`historical_changes`) alongside completeness
  signalling (`is_complete`).
- Persistent mode requires a trusted investor identity provider (section 4);
  without one, uploads fail closed with HTTP 503 before any job is created.

## 3. `ARBITRAGE_REFERENCE_SOURCE`

- Unset: CSV reference data from `data/sample/arbitrage.csv`.
- Set (for example `provider-a`): NAV/reference rows and as-of NAV lookups are
  served from the `arbitrage_funds` table filtered by this source. The value
  must be nonempty; database rows are loaded through
  `app/arbitrage/provider.py`.
- NAV ingestion (loading CSV rows into the table with a source label) is a
  separate operational task and is not triggered by uploads.

## 4. Host application identity override

Investor identity is deliberately not derived from CAS documents, form
fields, headers, or any client-controlled input. It must come from the host
application's trusted authentication/account context. The service exposes
one override point:

```python
# host application wiring example
import app.main as api

def trusted_identity_from_request(request) -> str | None:
    # Resolve the authenticated account from your own auth layer.
    # Returning None/blank, or a PAN-shaped value, fails closed (HTTP 503).
    return request.state.account_id

api.app.dependency_overrides[api.get_trusted_investor_ref_provider] = (
    lambda: trusted_identity_from_request
)
```

- Default provider: `app.main.get_trusted_investor_ref_provider` returns
  `None`, so persistent uploads fail closed until a host installs an
  override (sync or async callables are supported).
- Missing, empty, non-string, or PAN-shaped references are rejected with
  HTTP 503 before job-store creation.
- PAN-shaped references (`[A-Z]{5}\d{4}[A-Z]`) are rejected because a PAN is
  sensitive personal data: storing or echoing it as an investor key would
  re-expose PII the pipeline otherwise redacts, and it would invite using
  document contents as an identity source. Use an opaque account identifier
  instead.

## 5. Privacy guarantees operators should expect

- Upload responses omit raw PAN, investor names and folio values. Persistent
  responses include the resolver-provided opaque account reference. Never
  return an email address, a name or a credential from the resolver.
- Persisted `Result.result_json` is redacted before storage; holdings store
  only a SHA-256 `folio_hash`, never raw folios.
- `folio_hash`, financial fields, statement metadata, `is_complete`, and
  `historical_changes` are preserved end to end.
- Logs emit allowlisted structured fields only; passwords, document text,
  and financial values are never logged.

## 6. Password-protected PDFs and idempotency across restarts

Passwords are used only for PDF decryption. Idempotency keys fingerprint the
PDF bytes, reference/config fingerprints, investor scope, and a keyed
process-local fingerprint of the password. Consequence: within one process,
resubmitting the same password-protected PDF reuses its completed job; after
a process restart, the same submission is processed again as a new job,
because no reusable offline password hash is stored. Operators relying on
cross-restart duplicate suppression for encrypted documents should plan
accordingly (for example, accept the reprocessing cost or supply a stable
keyed secret as a future configuration decision).

## 7. Job-store durability note for library callers

`process_cas_batch` keeps a process-local in-memory job store as the default
for nonpersistent library and scheduler-style usage; such usage emits the log
event `cas_batch_in_memory_job_store`. Supplying persistent report metadata
(`report_values_provider`) without an explicit durable `job_store` is
rejected with a `ValueError`, so persistent-style library usage can never
appear durable when it is not.

## 8. Health and readiness

- `/health`: liveness only.
- `/ready`: verifies the configured reference source (CSV or database) and
  scheduler readiness; returns 503 with check details when a dependency is
  unavailable.

## 9. Scheduler

The opt-in daily scheduler (`CAS_SCHEDULER_ENABLED`, `CAS_SCHEDULER_DAILY_TIME`,
`CAS_SCHEDULER_TIMEZONE`) reuses the batch processor unchanged. Its cadence,
locking, and workflow semantics are outside per-request configuration and are
not altered by upload settings.

## 10. Quick reference

| Setting | Default | Meaning |
|---|---|---|
| `PERSISTENT_UPLOADS_ENABLED` | `false` | Durable job-backed uploads |
| `ARBITRAGE_REFERENCE_SOURCE` | unset | Unset = CSV; set = database source label |
| `DATABASE_URL` | unset | Required only for database-backed functionality |
| `MAX_PDF_UPLOAD_SIZE_BYTES` | application default | Upload size ceiling |
| `CAS_SCHEDULER_ENABLED` | `false` | Opt-in daily scheduler |


## 11. Scheduled processing (Phase 8)

The daily scheduler supports three integration levels:

1. **CSV scheduler** — `build_local_daily_scheduler()` keeps the original
   nonpersistent daily workflow (sample CSV reference data, process-local job
   tracking).
2. **Database NAV scheduler** — `build_database_daily_scheduler()` serves
   reference/NAV rows from the database while scheduled processing stays
   nonpersistent, preserving earlier integrations unchanged.
3. **Persistent scheduler** — `build_persistent_daily_scheduler(...)` runs
   each daily batch through `DatabaseJobStore`, so every scheduled report
   becomes a durable, idempotent job with persisted holdings/transactions,
   redacted results, and historical comparison.

### Trusted identity for scheduled reports

Persistent scheduled processing requires a host-supplied
`scheduled_identity_resolver` mapping each provider report input to an opaque
trusted account identifier:

```python
# host wiring example — resolver reads your own account mapping
from app.services.daily_cas_workflow import build_persistent_daily_scheduler

scheduler = build_persistent_daily_scheduler(
    source="provider-a",
    scheduled_identity_resolver=lambda report: account_for_upload_path(
        report.get("pdf_path")
    ),
)
```

The resolver is the only accepted identity source for scheduled jobs. The
scheduler rejects construction without it in persistent mode, resolves and
validates every report identity (nonempty string, PAN-shaped values refused)
before any job is created, and fails the scheduled run closed when identity
is unavailable. Identity is never derived from PAN, PDF contents, filenames,
or any document metadata.

### Reliability semantics

- Duplicate scheduled invocations reuse completed durable jobs (no
  reprocessing); concurrent scheduler executions remain serialized by the
  existing execution lock.
- Failed scheduled jobs persist failure metadata without a result and remain
  retryable; jobs that failed with a persisted result are not retried.
- Before each persistent run, stale `RUNNING` claims older than
  `stale_recovery_after` (default 12 hours) are marked `FAILED` so a later
  claim can retry them; claim-generation fencing prevents recovered jobs from
  overwriting newer successful results.
- A missing or failing database job store fails the scheduled run closed with
  a structured `cas_scheduler_job_store_unavailable` event followed by the
  existing `cas_batch_failed` event; the scheduler never silently falls back
  to in-memory persistence for persistent scheduled processing.
- Scheduled result summaries expose per-report durable identifiers
  (`job_id`, `report_id`) for traceability; logs carry only safe structured
  fields.


## 12. Stale RUNNING job recovery — operational note

Stale `RUNNING` job claims (created when a worker is interrupted mid-processing) are recovered automatically by the persistent scheduler before each daily run. The recovery window is controlled by `stale_recovery_after` on the scheduler (default 12 hours).

**HTTP upload path limitation:** the HTTP upload path (`/reports/upload`) does not run stale-job recovery automatically. If an application restart leaves a persistent upload job in the `RUNNING` state, re-submitting the same file will receive HTTP 409 until the next scheduled batch run fires recovery, or indefinitely if no scheduler is configured.

### Manual recovery

Confirm the maximum legitimate processing time and worker health before
recovering claims. Run this from the deployed environment with its approved
database configuration. The operation applies to all eligible jobs. It
uses the last heartbeat, falling back to start time, and updates recovery
metadata atomically. Adjust the timeout to match scheduler policy.

```python
from datetime import timedelta
from app.services.database_job_store import DatabaseJobStore

print(DatabaseJobStore().recover_stale_jobs(timedelta(hours=12)))
```

A later submission may reclaim a failed job without a result. Investigate
repeated recoveries and any `cas_job_persistence_failure_unrecoverable` event
before retrying. A database outage can prevent even the failure write.

## 13. Deployment and release checks

1. Configure the host's authenticated identity provider before enabling
   persistence. Supply a stable, tenant-scoped opaque identifier of at most
   100 printable characters. Leading and trailing whitespace is stripped.
   PAN tokens within an identifier are rejected. Use neutral filenames.
   The service filters recognizable PAN and folio formats but cannot identify
   every personal name or arbitrary identifier in a filename or free text.
2. Back up the database and verify restore access. With the intended
   database selected, run `python -m alembic upgrade head` once as the
   migration role and confirm `python -m alembic current` matches
   `python -m alembic heads`. Run workers under a separate runtime role.
   Keep test database variables outside the service environment.
3. Start the configured ASGI host behind an authenticated HTTPS gateway.
   Set request limits, disable body capture and SQL parameter logging,
   restrict temporary storage, and agree on retention and deletion for
   statements, results, backups and logs. Treat hashes as sensitive.
4. Check `/health` and `/ready`. Exercise `POST /reports/upload` twice with the
   same valid unencrypted synthetic statement and authenticated test account.
   Confirm one completed job, one report, redacted results and no residual
   PDF. Repeat with another account to verify isolation. Readiness alone
   does not exercise identity resolution or a durable write.
5. Run a single scheduler owner. Its lock is local to a process. Monitor
   stale claims and persistence errors. If rollout fails, stop ingestion
   and scheduling, preserve job records, and restore a schema-compatible
   application version. Reconcile claims before resuming traffic.

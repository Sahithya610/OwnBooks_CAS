# OwnBooks PMS integration guide

This guide describes the current CAS microservice contract for PMS backend
engineers. It covers synthetic and staging integration. Production requests
must pass through OwnBooks authentication and tenant authorization.

## Service shape

The FastAPI service exposes one processing operation, `POST /reports/upload`.
The request path validates and streams a PDF, extracts text, parses and
validates CAS data, matches holdings to reference funds, compares NAVs, and
returns schema `2.0`. Optional persistent mode records an idempotent job,
report, holdings, transactions and result, and computes historical changes
for that trusted account. `/health` is liveness; `/ready` checks reference
data and scheduler state. The scheduler is disabled by default and is not
started automatically by the HTTP application.

## Local setup

Use Python 3.11 (the CI runtime) and install dependencies from the repository
root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --require-hashes --only-binary=:all: -r requirements-dev.txt
Copy-Item .env.example .env
```

Run the API with `python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`.
CSV reference mode and direct processing work without a database. The checked
in CSV is sample data. For persistent local testing use `scripts.run_local_cas`
with synthetic fixtures only; it is a development launcher, not an identity
adapter for real traffic.

## Docker setup

`compose.yaml` starts PostgreSQL and the API. It requires `POSTGRES_USER`, `POSTGRES_DB` and the dedicated password files described in the Docker guide. The API disables persistent uploads, scraping and embedded
scheduling. Reference selection defaults to CSV. The one-shot `cas-migrate`
service upgrades the database before the API starts. See the
[Docker deployment guide](docker.md) for upgrade precautions and optional scraping.

```sh
docker compose build
docker compose up -d --wait
```

The default Compose file preserves the named `postgres_data` volume. Do not
use `docker compose down -v` against an environment whose data must be kept.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | unset | SQLAlchemy connection; needed for persistence or database NAV data. |
| `PERSISTENT_UPLOADS_ENABLED` | `false` | Enables durable jobs, persistence and history. Requires trusted identity wiring. |
| `ARBITRAGE_REFERENCE_SOURCE` | unset | Unset uses bundled sample CSV; set selects rows from the database source label. |
| `MAX_PDF_UPLOAD_SIZE_BYTES` | `10485760` | Maximum PDF upload size. Multipart overhead has a separate allowance. |
| `CAS_SCHEDULER_ENABLED` | `false` | Opts in to daily scheduler wiring by the host. |
| `CAS_SCHEDULER_DAILY_TIME` | unset | Required schedule time in `HH:MM` when enabling a daily scheduler. |
| `CAS_SCHEDULER_TIMEZONE` | `UTC` | Scheduler timezone. |
| `LOG_LEVEL` | `INFO` | Logging threshold. |

## Database migrations and modes

Run `python -m alembic upgrade head` against the intended database, then
`python -m alembic current` and `python -m alembic heads`. CI also runs
`alembic check`. Direct mode (`PERSISTENT_UPLOADS_ENABLED=false`) does not
write reports or history. Persistent mode stores tenant-scoped records and
reuses completed duplicate uploads; simultaneous duplicates may receive 409.
The HTTP upload path does not recover abandoned running jobs automatically;
an operator must recover them or wait for configured persistent scheduler
recovery. Do not silently use an in-memory store for persistent processing.

## Upload contract

Send multipart form data with required `file` and optional `password` fields:

```sh
curl -X POST http://127.0.0.1:8000/reports/upload \
  -F 'file=@statement.pdf'
```

Example success excerpt (illustrative values):

```json
{
  "schema_version": "2.0",
  "processing_id": "9e1db336-e701-46a6-ab39-14be2608f019",
  "report_id": null,
  "processing_date": "2026-12-15T15:00:00+00:00",
  "investor_ref": null,
  "status": "COMPLETED",
  "validation_status": "VALID",
  "is_valid": true,
  "schemes": [],
  "transaction_analysis": {"scheme_summaries": [], "total_invested_amount": 0.0, "total_current_value": 0.0},
  "switch_analysis": {"candidates": [], "total_potential_value": 0.0},
  "errors": [],
  "warnings": []
}
```

In direct mode `processing_id` is request-scoped and `report_id` and
`investor_ref` are null. In persistent mode `processing_id` is the durable job
ID, and the response includes the report ID and trusted opaque account
reference. Identical completed submissions for that account/configuration
reuse the completed result. A document's identity must never come from form
fields, headers supplied by the caller, or CAS contents. See the complete
response shape and field semantics in [API.md](API.md).

## Errors

| HTTP status | Meaning |
|---:|---|
| 400 | Invalid filename, empty/non-PDF/unreadable document, password error, scanned content needing OCR, or unsupported layout. |
| 409 | Matching persistent job is already in progress or cannot be reclaimed. |
| 413 | PDF or multipart request exceeds configured size limit. |
| 422 | Request shape or persistent CAS validation failed. |
| 500 | Unexpected processing or matching failure; details are sanitized. |
| 503 | Requested reference, trusted identity, or persistence dependency is unavailable. |

Direct mode can return HTTP 200 with `validation_status: INVALID` and
structured errors for CAS validation findings. Callers must inspect that
field, `is_complete`, and `errors`; HTTP 200 alone does not mean a valid
statement. Request validation is sanitized to `{"detail":"Invalid request"}`.

## Trusted identity integration

The host provides identity through FastAPI's dependency override for
`get_trusted_investor_ref_provider`. The override is a zero-argument factory
returning a sync or async callable that receives the FastAPI `Request` and
returns a stable opaque tenant/account reference. The implementation is in
`app/main.py`; the service validates the value and fails closed if it is
missing. Persistent mode cannot be enabled safely until the PMS installs this
adapter. Keep authentication and authorization at the trusted host boundary,
authorize each upload for the resolved account, and never return names,
emails, credentials, or PANs as the reference. The service does not implement
production authentication or tenant authorization.

## NAV reference integration

The default is `data/sample/arbitrage.csv` and must be treated as sample data.
An approved host/provider can populate `arbitrage_funds` and configure
`ARBITRAGE_REFERENCE_SOURCE` to its source label. `DatabaseArbitrageReferenceProvider`
loads normalized data and supports as-of NAV lookup. Validate the approved
provider's schema, freshness, missing/duplicate rows, outages and data
licensing before use. NAV differences are observations, not profits or
recommendations. No live approved provider is configured by this repository.

## Scheduler

Scheduler settings are opt-in. The host must construct and start one scheduler
owner with report/reference providers; `app.main` does not do so. Persistent
scheduled jobs additionally need a trusted `scheduled_identity_resolver` and
durable job store. Scheduler locks are process-local, so run one owner unless
an external coordination mechanism is added by the host. `/ready` reports
scheduler status but does not prove a durable write or identity resolution.

## Known limitations and company prerequisites

- Real-world CAMS, KFintech and consolidated CAS compatibility is **NOT
  VERIFIED** without authorized anonymized samples; checked-in documents are
  synthetic. Scanned PDFs require OCR, which is not included.
- The parser's supported layouts and precision policy need validation against
  authorized provider statements. Business decisions for rounding,
  opening cost basis, completeness and switch eligibility require OwnBooks
  approval. A NAV gap is not an arbitrage profit.
- Encrypted-document idempotency uses a process-local keyed fingerprint;
  duplicate replay after restart or across workers can create another report.
- The service has no production authentication or tenant authorization.
  OwnBooks owns authenticated ingress, account scoping, TLS, rate/concurrency
  controls, database least privilege, backups/restore, retention/deletion and
  proxy body-log restrictions.
- A default sample NAV source is not suitable for production. OwnBooks must
  approve and operate a live reference source and its freshness policy.
- Dependency scan on 22 Dec 2026 found Pillow 13.0.0 affected by
  CVE-2026-137940. The patched upstream release is 13.1.0, but the configured
  package index exposed only 13.0.0 during this acceptance run. Upgrade Pillow
  when 13.1.0 is available from the approved package source. The service does
  not call Pillow ImageMath; Pillow is currently used by the scanned-PDF test
  fixture generator.

## Troubleshooting

- **`/ready` returns 503:** inspect `detail.checks`; confirm reference CSV or
  selected database source is valid and the configured scheduler is started
  (or disabled intentionally).
- **Persistent upload returns 503:** verify `DATABASE_URL`, migrations,
  database connectivity and host identity override. The default identity
  provider intentionally returns no identity.
- **Upload returns 409:** an identical persistent job may be processing or a
  stale job may need operator recovery. Check job status before retrying.
- **Upload returns 400 for a scanned file:** provide a text-based statement;
  OCR is not part of this service.
- **Upload returns 413:** check `MAX_PDF_UPLOAD_SIZE_BYTES` and any upstream
  request-size limit together.
- **Container cannot connect to PostgreSQL:** use the Compose service name
  `db` on port `5432` from the API container; host processes use the published
  host port configured by the operator.

## Scraping authorization

The production PMS session and authorization contract is external. Both mounts
use `app.api.scraping_access.trusted_scraping_access`. Install a FastAPI
dependency override on each application that authenticates the request with
the trusted host, checks tenant and service scope, then returns a
`ScrapingAccess` with explicitly authorized capabilities. Return None for an
unauthenticated request. Never map arbitrary headers, form fields or document
contents directly to permissions. The current registry is global. Do not
grant tenant-local identities global access without scope review.

- `monitor` permits registry GETs, operational health and all monitoring reads.
- `administer_registry` allows POST, PUT and PATCH. It does not imply monitoring.
- Only process liveness at `/health` is public among the scraping health routes.
- Absent identity returns 401. Insufficient permission returns 403. A disabled
  feature can still return 503 after authorization. The stock adapter grants nothing.

Administrative audit events contain the action and outcome only. Correlate
operator identity in the trusted PMS audit system. Do not send request bodies,
target URLs, account names, CAS identifiers or credentials to application logs.
The investor resolver remains a separate dependency. Compose keeps durable
CAS uploads disabled until the real PMS identity contract is verified.

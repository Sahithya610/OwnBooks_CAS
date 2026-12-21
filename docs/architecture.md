# Architecture and Integration Status

## Runtime request path

```mermaid
flowchart LR
    PMS[OwnBooks PMS or API client] --> API[FastAPI request boundary]
    API --> Limits[Multipart size and filename checks]
    Limits --> PDF[PDF extraction and scanned-page detection]
    PDF --> Parse[CAS text parser]
    Parse --> Validate[CAS and financial validation]
    Validate -->|valid| Match[Fund matcher]
    Validate -->|invalid| Envelope[Processing envelope with errors]
    Match --> Analyze[Transaction analysis]
    Analyze --> Switch[Unmatched holding candidates]
    Switch --> Envelope
    Envelope --> API
    API --> PMS
    RefCSV[Sample arbitrage CSV] --> Match
```

`app.main` owns the FastAPI boundary: request parsing, streamed file staging, HTTP status mapping, safe structured logging, and cleanup. It delegates PDF-to-analysis work to `app.services.cas_processor.process_cas_pdf`. The reusable processor calls the PDF reader, parser, validator, fund matcher, transaction analyzer, and switch analyzer. Any validation error makes all three downstream fields null.

The upload API currently uses only the bundled sample reference CSV. Direct processor and batch callers can supply reference records or a built index. The sample CSV is synthetic/sample data, not a verified production arbitrage feed.

## Feature status

| Feature | Status | Current implementation and boundary |
|---|---|---|
| PDF upload and extraction | Implemented for current supported patterns | Header check, configured byte cap, password support, corrupt/blank rejection, scanned/mixed-page rejection. OCR is not implemented. |
| CAS layouts | Partially implemented | Tabular and compact patterns used by the synthetic fixtures, including different ordering and multiple pages. Real CAMS/KFintech versions are not certified. Unsupported/ambiguous layouts error. |
| CAS validation | Implemented for current schema | ISIN/duplicate checks, numeric/finite/nonnegative values, NAV and valuation checks, transaction type/sign checks, and opening/transaction/closing reconciliation. It is fixture-verified. |
| Multiple folios | Implemented | Holding identity and duplicate transaction checks are scoped to each parsed scheme/folio. Same ISIN across folios remains separate. |
| Transaction analysis | Implemented for supported types | Purchase, SIP, redemption, switch-in/out. Opening holdings are included in current value. Internal switches are excluded from external net-invested totals. No historical acquisition cost is inferred. |
| Fund matching | Implemented with limits | Exact normalized ISIN primary; namespace-qualified exact scheme-code fallback for direct callers with missing ISIN. No fuzzy matching. API still uses sample CSV. |
| Switch analysis | Partially implemented | Emits unmatched holdings as candidates and sums their valuation. It is not a recommendation/comparison engine. |
| Health and readiness | Implemented | Liveness endpoint and reference-file/scheduler readiness. DB is omitted because request processing does not use it. |
| Structured logs | Implemented for application events | Allowlisted JSON fields; avoids CAS values, PANs, investor names, passwords, and raw exception messages. Reverse proxies must also avoid request-body logging. |
| Batch processing | Implemented as an in-process Python service | Independent report results, one reference index per batch, JSON-safe summary, and generated temporary files for byte inputs. No batch HTTP endpoint. |
| Scheduler | Implemented as an opt-in service, not wired at application startup | APScheduler supports injected providers, manual run, one in-process execution lock, and graceful lifecycle. It does not collect data. |
| Idempotency and tracking | Partially implemented | Atomic claims and job states in `InMemoryJobStore`; successful duplicate replay and failed-job retry. Nothing persists across process restart or is shared across workers. |
| Database | Partially implemented, not on request path | SQLAlchemy models and Alembic migration scripts exist and database tests use isolated SQLite by default. There is no persistence repository/adapter wired into CAS processing, batch jobs, or matching. |
| Pydantic response builder | Pending | `app/output/schemas.py` has models, but `app/output/builder.py` is empty and the HTTP endpoint returns its existing dictionary envelope without schema validation. |
| Normalization | Partial and not integrated | `normalize_cas_data` makes shallow copies and adds `normalized_scheme_name`; no upload/batch caller uses it. |
| Production arbitrage collection/comparison | Pending | No daily external data provider, production-grade reference feed, comparison/change pipeline, or real-world compatibility evidence. |
| PMS authentication/authorization | Pending contract | No authentication or tenant authorization is defined. Do not expose publicly until PMS identity, roles, tenant isolation, and audit contract are agreed and deployed. |

The end-to-end tests exercise 12 **synthetic** fixtures. Eight are accepted as valid CAS, three return HTTP 200 with validation failures and skipped downstream outputs, and the scanned fixture is rejected with HTTP 400/OCR-required. Passing these cases is not evidence of real provider compatibility.

## Module map and incomplete/overlapping areas

| Area | Current owner/file | Status |
|---|---|---|
| HTTP API | `app/main.py` | Live endpoints: `/`, `/health`, `/ready`, and `/reports/upload`. |
| Upload controls | `app/upload_security.py` | Per-file and full multipart limits, filename validation, PDF signature check. |
| CAS processing service | `app/services/cas_processor.py` | Reusable business orchestration, independent of FastAPI. |
| Batch/idempotency | `app/services/batch_processor.py`, `app/services/job_store.py` | In-process service and protocol; no persistent implementation. |
| Daily schedule | `app/scheduler.py` | APScheduler utility; application startup does not instantiate it or provide data sources. |
| Extraction and validation | `app/extraction/` | PDF reader, parser, validator, canonical transaction type mapping. |
| Fund matching | `app/services/fund_matcher.py` | Active implementation and sample CSV loader. |
| Transaction/switch outputs | `app/services/transaction_analyzer.py`, `app/services/switch_analyzer.py` | Active service implementations. |
| Pydantic response types | `app/output/schemas.py` | Present but incompatible in field/type shape with current upload output and not applied. |
| Database | `app/db/models.py`, `app/db/session.py`, `migrations/` | Models and migration history only; no repositories or pipeline adapter. |

The following modules are currently empty placeholders: `app/api/routes.py`, `app/pipeline.py`, `app/output/builder.py`, `app/config.py`, `app/arbitrage/loader.py`, `app/matching/matcher.py`, `app/comparison/comparator.py`, `app/changes/detector.py`, `app/identification/fund_identifier.py`, `app/ingestion/store.py`, `app/ingestion/validate.py`, and `app/core/errors.py`. `app/core/logging.py` is also empty; the active implementation is `app/logging_config.py`. These names should not be treated as active capabilities. They overlap conceptually with active service code if later filled in, so ownership should be agreed before adding parallel implementations.

There are also multiple configuration ownership points: database settings live in `app/db/session.py`, scheduler settings in `app/scheduler.py`, upload size in `app/upload_security.py`, and log level in `app/logging_config.py`; `app/config.py` is empty. No shared settings object currently unifies them.

### Cleanup/audit observations

- `app.main` binds `exc` in the `ReferenceDataError`, `InvalidCASDataError`, and `FundMatchingExecutionError` handlers but does not use those names. These are harmless unused local bindings.
- `app/db/session.py:init_db()` prints a status line directly; it is not used by the upload service and is intended for explicit test/disposable setup. Prefer the documented Alembic command for real schema changes.
- `app/services/fund_matcher.py` is the active loader, validator, exact matcher, and scheme-code matcher. Do not add a second implementation to the currently empty `app/arbitrage/loader.py`, `app/matching/matcher.py`, or `app/identification/fund_identifier.py` without defining which interface owns each concern.
- There is no configured lint/unused-import tool in `requirements.txt`; the findings above are the concrete unused/debug items found during this review, not a claim that a repository-wide linter is clean.

## PMS integration contract

PMS can currently call `POST /reports/upload` using multipart `file` and optional `password`, then consume the raw response envelope documented in [API.md](API.md). The response contains investor identifiers and detailed holdings/transactions. PMS must store/handle it as sensitive data. TLS, caller authentication, tenant authorization, request limits, and audit behavior must be supplied by an agreed integration layer; none is present in this service.

There is no upload endpoint parameter for reference data, no batch HTTP endpoint, no job lookup endpoint, and no database-backed report retrieval endpoint. The FastAPI response is not the `CASResponseSchema` shape.

## Member 2 integration interface

Current interface gaps to resolve with Member 2 before enabling the final JSON builder:

1. Agree on the normalization call location and function contract. Existing `normalize_cas_data(cas_data)` is not used by the API and currently expects a `schemes` list.
2. Agree on an adapter from the raw process result (`filename`, `cas_data`, `errors`, `is_valid`, `matching_result`, `transaction_analysis`, `switch_analysis`) to `CASResponseSchema` via a builder.
3. Reconcile field names: parser uses `amc`, `nav`, `opening_units`, and `folio`; schema expects `amc_name`, nested `cas.closing_nav`, and currently has no opening balance field.
4. Reconcile types: parser and analyzer use numeric floats/integers and nulls; `TransactionSchema` and `CASDetailsSchema` currently declare financial values as strings.
5. Reconcile match vocabulary: active matcher returns `ISIN` or `SCHEME_CODE` plus `match_status`/`match_reason`; schema currently allows `ISIN`, `CODE`, `FUZZY_NAME`, or `NONE` and requires `confidence` and `assumption`.
6. Define stable `processing_id`, `report_id`, `processing_date`, and privacy-safe `investor_ref` creation, plus how invalid CAS and empty holdings map to schema status/errors.

Until those contracts are reconciled, do not claim the route validates or emits `CASResponseSchema`.

## Member 3/database integration interface

The existing `JobStorage` protocol in `app/services/job_store.py` is the intended seam. A persistent adapter can be supplied to `process_cas_batch(job_store=...)`, but none is implemented. The existing DB `Job` model has `report_id`, database-specific states (`QUEUED`, `RUNNING`, `COMPLETED`, `PARTIAL`, `FAILED`), attempts, and start/finish timestamps; it does not currently model the service's idempotency key, duration, or processing counts. The service maps `PENDING` to `QUEUED`, but an adapter still needs atomic claim/retry semantics, transaction boundaries, and result retention rules.

The adapter must implement the current protocol methods:

```python
claim(idempotency_key) -> (job, disposition)  # claimed | completed | running
mark_running(job_id) -> job
complete(job_id, result, processing_counts, duration_seconds) -> job
fail(job_id, processing_counts, duration_seconds, result=None) -> job
```

`job` must provide the fields consumed by the batch service: `job_id`, `status`, `attempts`, `created_at`, `started_at`, `completed_at`, `duration_seconds`, `processing_counts`, and (for completed duplicate replay) `result`. `claim` must be atomic across all service processes. Failed jobs must be claimable for retry; completed jobs must return a reusable completed disposition. The public result maps the in-process `PENDING` state to database `QUEUED`.

Other required decisions: how reports are created, how file hashes map to report IDs, how holdings/transactions/results are persisted, encryption/retention/deletion policy for sensitive CAS payloads, and whether idempotent replay returns stored full CAS data. Database models alone do not provide this integration.

The current Alembic history is a linear chain from the initial schema (`e0275c35e243`), through report description (`0195020c7491`) and report status (`c77b531c1bfc`), followed by holding financial constraints (`32631028b938`), transaction NAV constraint (`9625309a516f`), and arbitrage NAV constraint (`50fb9affa74b`). Apply it with `python -m alembic upgrade head` against the intended database. The test fixture sets `DATABASE_URL` to isolated SQLite by default; a separately supplied `OWNBOOKS_TEST_DATABASE_URL` should point only to a disposable test database.

## Idempotency across restarts and workers

Batch idempotency keys include PDF content, reference data, processing configuration, and an HMAC fingerprint for a supplied PDF password. The HMAC key is random and process-local. This prevents storing a raw password or reusable unkeyed password hash, but means the same encrypted input produces a different idempotency key after a restart. It also differs across worker processes.

For persistent idempotency, the persistent adapter and service need a deliberately managed server secret (for example a secret-manager-provided HMAC key), key versioning/rotation rules, and atomic unique-key claims. Never persist the raw password. A shared database lock/unique constraint must resolve simultaneous claims across workers. Until that exists, keep the scheduler in one designated process; APScheduler is in-process and each worker would otherwise run its own schedule.

## Deployment requirements and limitations

- Set `MAX_PDF_UPLOAD_SIZE_BYTES` and enforce compatible request-body limits in the ingress proxy. The application default is 10 MiB plus 64 KiB multipart overhead.
- Set `LOG_LEVEL` explicitly and keep application/request body logging disabled at every proxy layer.
- Terminate TLS at an approved ingress and define PMS authentication, authorization, tenant isolation, rate limits, upload concurrency, and audit retention.
- Run API workers according to available CPU/memory and protect against aggregate concurrent PDF parsing. The application has a per-request size bound but no global upload semaphore/rate limiter.
- Run the scheduler in a single designated process unless a distributed scheduler/leader lock is added. It is disabled by default and has no providers configured by the application.
- Provide production CAS/reference data sources and validate licenses, freshness, and source-specific identifiers. Current CSV is sample data.
- Implement persistence and retention controls before treating the in-memory job store as production job tracking.
- Use migrations for schema changes. `Base.metadata.create_all()` in `init_db()` is for disposable/test setup, not schema upgrades.
- Synthetic tests do not verify real CAMS/KFintech layouts or production arbitrage data.

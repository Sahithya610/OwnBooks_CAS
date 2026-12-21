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
| Idempotency and tracking | Partially implemented | `InMemoryJobStore` provides in-process claims and retries. `DatabaseJobStore` can persist job claims and results across process restarts when supplied to a workflow; not every processing workflow is configured to use it. |
| Database | Implemented persistence components; API integration is incomplete | SQLAlchemy models, repositories, `PersistenceAdapter`, and `DatabaseJobStore` exist. The upload route does not use database-backed historical snapshot retrieval or change detection. |
| Pydantic response builder | Implemented for v2 | `app/output/schemas.py` and `app/output/builder.py` define and validate the standardized response used by `/v2/reports/upload`. The legacy upload route retains its raw processing response. |
| Normalization | Implemented helpers; processor integration is incomplete | `app/normalization/normalize.py` provides field and CAS-data normalization. The active `process_cas_pdf()` flow does not call `normalize_cas_data()`. |
| Arbitrage reference and NAV comparison | Implemented components; production integration is incomplete | Reference loading/repository support and the standalone Decimal comparator exist. There is no verified production NAV feed or integrated as-of comparison in the upload flow. |
| Historical change detection | Pure detector implemented; database/API integration pending | `app/changes/detector.py` compares supplied report snapshots. Snapshot retrieval and response/API integration are not implemented. |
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
| Standardized output | `app/output/schemas.py`, `app/output/builder.py` | Validated v2 response contract and builder; no historical detector result mapping yet. |
| Reference NAV comparison | `app/arbitrage/`, `app/comparison/comparator.py` | Reference repository/loading and pure comparator; processor integration and production feed remain pending. |
| Historical changes | `app/changes/detector.py` | Pure snapshot-to-snapshot detector; no database snapshot selector or API integration. |
| Database | `app/db/models.py`, `app/db/repositories/`, `app/db/persistence.py`, `app/services/database_job_store.py` | Models, repositories, persistence adapter and job store exist. They do not yet supply prior snapshots to the historical detector or wire it into the upload response. |

The following modules remain empty placeholders: `app/api/routes.py`, `app/pipeline.py`, `app/config.py`, `app/ingestion/store.py`, `app/ingestion/validate.py`, and `app/core/errors.py`. `app/core/logging.py` is empty; active logging configuration is in `app/logging_config.py`. The normalization, identification, matching, reference data, comparator, response builder, and change detector modules listed elsewhere in this document are implemented components, though some are not integrated into the request path.

There are also multiple configuration ownership points: database settings live in `app/db/session.py`, scheduler settings in `app/scheduler.py`, upload size in `app/upload_security.py`, and log level in `app/logging_config.py`; `app/config.py` is empty. No shared settings object currently unifies them.

### Cleanup/audit observations

- `app.main` binds `exc` in the `ReferenceDataError`, `InvalidCASDataError`, and `FundMatchingExecutionError` handlers but does not use those names. These are harmless unused local bindings.
- `app/db/session.py:init_db()` prints a status line directly; it is not used by the upload service and is intended for explicit test/disposable setup. Prefer the documented Alembic command for real schema changes.
- `app/services/fund_matcher.py` is the active loader, validator, exact matcher, and scheme-code matcher. Do not add a second implementation to the currently empty `app/arbitrage/loader.py`, `app/matching/matcher.py`, or `app/identification/fund_identifier.py` without defining which interface owns each concern.
- There is no configured lint/unused-import tool in `requirements.txt`; the findings above are the concrete unused/debug items found during this review, not a claim that a repository-wide linter is clean.

## Historical change detector

`app/changes/detector.py` is a pure Python component. It has no database, API, or file-system dependency. Callers construct frozen `ReportSnapshot` and `HoldingSnapshot` dataclasses and pass the current snapshot and an optional previous snapshot to `detect_historical_changes()`; the function returns a structured `ChangeDetectionResult` containing typed holding changes and warnings.

Holding identity is the pair `(normalized folio_hash, normalized ISIN)`. ISIN uses the project normalization helper; folio hashes are trimmed and case-folded. Scheme code, scheme name, and AMC are not fallback identity keys. Duplicate keys and incomplete identity keys produce `AMBIGUOUS_MATCH` results with the affected holding IDs rather than guessed pairings.

Unit comparisons use finite `Decimal` values. A uniquely matched holding can be reported as `UNITS_INCREASED`, `UNITS_DECREASED`, `UNITS_UNCHANGED`, or `UNITS_UNAVAILABLE` when either units value is missing. A complete first report classifies uniquely identified holdings as new. An incomplete first report does not classify holdings as new. An incomplete previous snapshot stops comparison; an incomplete current snapshot allows matched-unit comparisons but suppresses new/removed classifications. Complete snapshots can produce `NEW_HOLDING` and `REMOVED_HOLDING` outcomes.

The detector does not retrieve snapshots from the database, choose the previous report, or populate API responses. Database snapshot retrieval and API integration are not yet implemented.

## PMS integration contract

PMS can call `POST /reports/upload` for the raw processing envelope or `POST /v2/reports/upload` for the standardized response. The legacy response contains investor identifiers and detailed holdings/transactions. PMS must store/handle it as sensitive data. TLS, caller authentication, tenant authorization, request limits, and audit behavior must be supplied by an agreed integration layer; none is present in this service.

There is no upload endpoint parameter for reference data, no batch HTTP endpoint, no job lookup endpoint, and no database-backed historical report retrieval endpoint. The legacy FastAPI response is raw; the v2 endpoint validates and returns `CASResponseSchema`.

## Member 2 integration boundaries

The normalization helpers, fund matcher, NAV comparator, standardized response builder, and pure historical detector are separate components. The v2 response builder is integrated at the API boundary, but the standalone NAV comparator is not called by `process_cas_pdf()`. The historical detector has no database snapshot loader and its `ChangeDetectionResult` is not mapped into the response schema. The processor also does not assign stable report/processing IDs or an opaque investor reference; callers may provide those to the output builder.

## Database integration boundaries

The repository layer, `PersistenceAdapter`, and `DatabaseJobStore` implement database-backed report/job/holding/transaction/result persistence. The `JobStorage` protocol remains the batch service seam. These components do not yet provide a historical snapshot selection policy or connect the pure change detector to upload processing and standardized responses. Existing data also requires an agreed definition of snapshot completeness and consistent caller-supplied investor references before historical comparison can be enabled.

`DatabaseJobStore` implements the current protocol methods for database-backed job tracking. It can be supplied to the batch service; workflows that do not use this store remain in-process:

```python
claim(idempotency_key) -> (job, disposition)  # claimed | completed | running
mark_running(job_id) -> job
complete(job_id, result, processing_counts, duration_seconds) -> job
fail(job_id, processing_counts, duration_seconds, result=None) -> job
```

`job` must provide the fields consumed by the batch service: `job_id`, `status`, `attempts`, `created_at`, `started_at`, `completed_at`, `duration_seconds`, `processing_counts`, and (for completed duplicate replay) `result`. `claim` must be atomic across all service processes. Failed jobs must be claimable for retry; completed jobs must return a reusable completed disposition. The public result maps the in-process `PENDING` state to database `QUEUED`.

Other required decisions include the definition of a complete report, statement-date selection and tie handling, investor-reference provisioning, and encryption/retention/deletion policy for sensitive CAS payloads.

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

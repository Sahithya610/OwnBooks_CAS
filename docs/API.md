# CAS Microservice API

This document describes the HTTP interface currently exposed by `app.main:app`. It does not describe proposed PMS endpoints. FastAPI also publishes `/openapi.json`, `/docs`, and `/redoc` while its default documentation routes are enabled.

| Method | Path | Status | Purpose |
|---|---|---:|---|
| GET | `/` | 200 | Basic service greeting. |
| GET | `/health` | 200 | Process liveness. |
| GET | `/ready` | 200 or 503 | Reference data and scheduler readiness. |
| POST | `/reports/upload` | 200 or documented error status | Process one CAS PDF. |
| GET | `/openapi.json` | 200 | FastAPI generated OpenAPI description. |
| GET | `/docs` | 200 | Swagger UI. |
| GET | `/docs/oauth2-redirect` | 200 | FastAPI Swagger UI helper route. |
| GET | `/redoc` | 200 | ReDoc UI. |

## Base URL and content types

For local development, the base URL is `http://127.0.0.1:8000`. JSON endpoints return `application/json`. The upload endpoint consumes `multipart/form-data`.

## `GET /`

Basic service greeting. It is not a dependency health check.

**200 response**

```json
{"message":"OwnBooks CAS Microservice is running"}
```

## `GET /health`

Liveness check only. It does not check reference files, the scheduler, or the database.

**200 response**

```json
{"status":"alive"}
```

## `GET /ready`

Checks the configured CSV or database reference source and scheduler status. Does not test identity resolution or persistence writes.

**200 response**

```json
{
  "status": "ready",
  "checks": {
    "reference_data": "available",
    "scheduler": "disabled"
  }
}
```

Scheduler values may be `disabled`, `running`, `not_started`, `not_running`, `unavailable`, or `misconfigured`. A deliberately disabled scheduler is healthy. If a configured scheduler has not started, scheduler inspection fails, or reference data cannot be loaded, the response is HTTP 503:

```json
{
  "detail": {
    "status": "not_ready",
    "checks": {
      "reference_data": "available",
      "scheduler": "not_started"
    }
  }
}
```

The exact check values depend on the failed dependency. Internal exception messages and paths are not returned.

## `POST /reports/upload`

Processes one CAS PDF. FastAPI validates successful responses with `CASResponseSchema` (schema version `2.0`).

### Request fields

| Field | Location | Required | Type | Description |
|---|---|---:|---|---|
| `file` | multipart form | Yes | file | PDF document. The filename must end in `.pdf`, contain no path separators/control characters, and be at most 255 characters. |
| `password` | multipart form | No | string | Password for an encrypted PDF. Omit for an unencrypted PDF. |

Example:

```bash
curl -X POST http://127.0.0.1:8000/reports/upload \
  -F 'file=@statement.pdf' \
  -F 'password=PDF_PASSWORD'
```

Do not put real passwords in shell history or client logs. The API does not return the supplied password. Do not enable request-body logging in an ingress proxy.

### Successful HTTP response

**Breaking migration.** Clients using the old versioned URL must post to
`/reports/upload`. Clients consuming the raw dictionary must read
`schemes[].cas` for holding values and transactions and `schemes[].match`
for matching decisions. The old `cas_data` and `matching_result` fields
are internal. Read `errors[].message` and `warnings[].code` for findings.

Direct mode generates a processing UUID and UTC completion timestamp per
request. Report ID, investor reference and history are null. With persistent
uploads enabled, the processing ID is the job ID. The report ID, original
completion time and trusted opaque account reference accompany successful
results. Identical completed submissions within the same account and
configuration reuse the job. See [deployment](DEPLOYMENT.md) for encrypted
PDF replay limits. No investor identity is accepted from multipart fields.

Direct validation failures return HTTP 200 with `validation_status: INVALID`,
structured errors and null transaction and switch analyses. Persistent
validation failures return 422. For valid statements check `is_complete`
before inferring missing holdings. Historical comparisons use the preceding
completed upload for this account, ordered by receipt time and report ID.

Inspect `comparison.status`, freshness, dates and tolerance before using a
NAV observation. A difference is never a profit estimate. Switch candidates
represent unmatched holdings and their total is a valuation.

Example excerpt using illustrative values

```json
{
  "schema_version": "2.0",
  "processing_id": "9e1db336-e701-46a6-ab39-14be2608f019",
  "report_id": null,
  "processing_date": "2026-12-15T15:00:00+00:00",
  "investor_ref": null,
  "filename": "statement.pdf",
  "status": "COMPLETED",
  "validation_status": "VALID",
  "is_valid": true,
  "schemes": [
    {
      "amc_name": "Example AMC",
      "scheme_name": "Example Fund - Direct Growth",
      "scheme_code": "EX001",
      "isin": "INF000EXAMPLE1",
      "cas": {
        "opening_units": 10.0,
        "closing_units": 12.0,
        "closing_nav": 10.5,
        "valuation": 126.0,
        "as_of": "2026-12-15",
        "transactions": []
      },
      "arbitrage": {
        "matched_fund": "Example Arbitrage Fund",
        "isin": "INF000EXAMPLE1",
        "nav": 10.25,
        "nav_date": "2026-12-14",
        "source": "sample_csv"
      },
      "match": {
        "method": "ISIN",
        "confidence": 100.0,
        "assumption": false,
        "status": "MATCHED",
        "reason": null
      },
      "comparison": {
        "fields": [
          {"field": "nav", "cas": 10.5, "arbitrage": 10.25, "difference": 0.25, "equal": null}
        ]
      },
      "changes": [],
      "opportunity_analysis": {"enabled": false, "reason": null},
      "transaction_analysis": null,
      "status": "MATCHED",
      "errors": [],
      "warnings": []
    }
  ],
  "transaction_analysis": {
    "scheme_summaries": [],
    "total_invested_amount": 0.0,
    "total_current_value": 126.0
  },
  "switch_analysis": {"candidates": [], "total_potential_value": 0.0},
  "errors": [],
  "warnings": []
}
```

An empty but valid CAS has `schemes: []`, `errors: []`, `is_valid: true`, zero matching counts, and transaction totals of zero.

### HTTP errors

| Status | Meaning | Example detail |
|---:|---|---|
| 400 | Bad filename, empty/non-PDF content, unreadable/corrupt PDF, missing/incorrect password, scanned content requiring OCR, or unsupported parse layout | `{"detail":"The PDF password is incorrect"}` |
| 409 | Duplicate processing in progress or job cannot be reclaimed | `{"detail":"The request could not be processed"}` |
| 413 | PDF or multipart body exceeds configured limits | `{"detail":"Uploaded PDF exceeds the maximum allowed size"}` or `{"detail":"Upload request exceeds the configured size limit"}` |
| 422 | Invalid request shape or structurally invalid CAS data reaches matcher validation | `{"detail":"Invalid request"}` |
| 500 | Unexpected processing or matching failure | `{"detail":"CAS processing could not be completed"}` or `{"detail":"Fund matching could not be completed"}` |
| 503 | Unavailable reference data, trusted identity, or persistence dependency | `{"detail":"Fund reference data is unavailable or invalid"}` |

Error messages are sanitized and do not include stack traces, filesystem paths, supplied passwords, or raw exception messages. Only authorized callers should receive financial data.

## Internal matcher result semantics

Matched entries contain `match_method`, `match_status`, `cas_scheme`, `reference_fund`, and `nav_comparison`. Exact normalized ISIN matching is primary. `SCHEME_CODE` matching is a secondary direct-service option only when ISIN is missing and the two records share an explicit scheme-code namespace; conflicting present ISINs are never overridden. The upload parser currently does not populate scheme-code namespaces and the upstream CAS validator rejects missing ISINs, so this fallback is not available through the upload endpoint.

Unmatched entries retain the original CAS scheme fields and add `match_status: "UNMATCHED"` and a reason code such as `missing_isin`, `isin_not_found`, `empty_reference_data`, `scheme_code_namespace_missing`, `scheme_code_not_found`, or `scheme_code_metadata_conflict`. An unmatched holding is not a confirmed non-arbitrage fund. Repeated ISINs in different folios remain separate.

## Python service interfaces (not HTTP routes)

### `process_cas_pdf(pdf_path, filename, password=None, reference_data=None, reference_index=None)`

Implemented in `app.services.cas_processor`. Accepts an existing filesystem PDF path and returns the processing envelope used by the upload route. The caller owns the path lifecycle. Passing `reference_data=None` uses the sample CSV; callers may pass a record list or prebuilt matcher index.

### `process_cas_batch(reports, reference_data=None, *, job_store=None, processing_config=None)`

Implemented in `app.services.batch_processor`. `reports` is an ordered list/tuple of dictionaries, each with `filename` and exactly one of `pdf_path`/`path` or `pdf_bytes`/`content`; optional `password` is per report. Byte inputs are copied to generated temporary files, then removed. It returns ordered per-report objects under `results` and summary counts/timing under `summary`. It is not exposed as an HTTP endpoint.

The batch summary contains `total_reports`, `successful_reports`, `failed_reports`, `in_progress_reports`, `duplicate_reports`, `total_holdings_processed`, and `execution_duration_seconds`. Each result includes `index`, `filename`, `status`, `duplicate`, `result`, `job`, and `error`. Job metadata includes `job_id`, `status`, `attempts`, timestamps, duration, processing counts, and a `database_status` mapping. Failure objects contain a stable `code` and sanitized `message`. A representative shape is:

```json
{
  "results": [
    {
      "index": 0,
      "filename": "statement.pdf",
      "status": "success",
      "duplicate": false,
      "result": {"filename": "statement.pdf", "is_valid": true},
      "job": {
        "job_id": "<uuid>",
        "status": "COMPLETED",
        "attempts": 1,
        "created_at": "<UTC timestamp>",
        "started_at": "<UTC timestamp>",
        "completed_at": "<UTC timestamp>",
        "duration_seconds": 0.42,
        "processing_counts": {
          "holdings_processed": 1,
          "transactions_processed": 1,
          "matched_holdings": 1,
          "unmatched_holdings": 0
        },
        "database_status": "COMPLETED"
      },
      "error": null
    }
  ],
  "summary": {
    "total_reports": 1,
    "successful_reports": 1,
    "failed_reports": 0,
    "in_progress_reports": 0,
    "duplicate_reports": 0,
    "total_holdings_processed": 1,
    "execution_duration_seconds": 0.42
  }
}
```

### Scheduler

`DailyCASScheduler` takes zero-argument report and reference-data provider callables. `run_now()` invokes the batch service synchronously. `start()` schedules a daily APScheduler job only when enabled; the app does not instantiate/start a scheduler or configure providers at startup. See [architecture](architecture.md) for the required deployment wiring and process-local idempotency limits.

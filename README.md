# OwnBooks CAS Microservice

OwnBooks accepts Consolidated Account Statement (CAS) PDFs and extracts scheme holdings and transactions for validation and portfolio analysis.

## Integration documentation

- [HTTP API contract](docs/API.md): endpoints, multipart fields, JSON structure, status codes, and examples.
- [Architecture and integration status](docs/architecture.md): implemented/partial/pending features, module ownership, Member 2 and Member 3 interfaces, deployment requirements, and idempotency limitations.

## Architecture

The upload flow in `app/main.py` is:

1. Read an uploaded PDF into an operating-system temporary file.
2. Extract text with `pdfplumber` in `app/extraction/pdf_reader.py`. Encrypted files accept a form password; temporary files are removed after processing.
3. Parse supported tabular and compact layouts into a common dictionary in `app/extraction/cas_parser.py`.
4. Validate scheme fields, transaction signs, duplicate transactions, and financial reconciliation in `app/extraction/cas_validator.py`.
5. For valid data, match ISINs against `data/sample/arbitrage.csv`, analyze transactions, and identify switch candidates using `app/services/`.

Validation errors are returned with the parsed data and prevent matching and financial analysis. Scanned or mixed text/image PDFs are rejected because OCR is not implemented. The endpoint currently returns a plain JSON processing envelope; the Pydantic response schema is not applied to it.

## Setup

Python 3.11 is used by the project virtual environment. From the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

On macOS or Linux, activate with `source .venv/bin/activate` instead. Start the service with:

```text
uvicorn app.main:app --reload
```

The upload flow does not currently use the database. The database layer requires `DATABASE_URL` when its session module is imported. For local database work, copy `.env.example` to `.env` and replace its placeholders with your local PostgreSQL connection details. Keep `.env` untracked and never place real credentials in source files or fixture expectations. Install the PostgreSQL driver with the requirements above, then apply the schema with:

```bash
python -m alembic upgrade head
```

`python scripts/create_tables.py` runs the same Alembic upgrade. `app/db/session.py:init_db()` remains available for test or disposable environments, but `create_all()` does not apply schema migrations.

## API usage

### Health and readiness

- `GET /health` is a liveness check and returns `{"status":"alive"}` while the application process can serve requests.
- `GET /ready` checks that the arbitrage reference data can be loaded and validated. It returns `{"status":"ready","checks":...}` when available, or HTTP 503 with sanitized dependency statuses when a required dependency is unavailable.
- The readiness response includes scheduler status (`running`, `disabled`, or an unavailable state). An intentionally disabled scheduler does not make the service unready. The database is not checked because the current CAS request pipeline does not depend on database persistence.

Set `LOG_LEVEL` to a Python logging level such as `INFO`, `WARNING`, or `DEBUG`; the default is `INFO`. Application logs use structured JSON fields and omit CAS message text and investor or financial values.

### Upload security and deployment

`MAX_PDF_UPLOAD_SIZE_BYTES` sets the per-PDF limit; it defaults to 10 MiB and must be a positive integer. The upload route reads in bounded chunks, and an ASGI request-body limit rejects oversized multipart uploads before form parsing. The route checks a PDF header and then uses the PDF reader to validate and parse the document. Filenames containing path separators, control characters, unsupported suffixes, or excessive length are rejected; temporary files use generated names and are deleted after processing.

PDF passwords are passed only to PDF extraction and are not logged or included in responses. Do not enable request-body logging in the reverse proxy or application server. `.env` and `.env.*` files are ignored except `.env.example`; keep real credentials out of source control.

The service does not currently define PMS authentication or user-level authorization. Before exposing it to PMS users, deploy behind TLS and an agreed authentication and authorization gateway, with request rate/concurrency limits and proxy upload limits. The identity claims, roles, tenant boundaries, and audit requirements need an integration contract; this repository does not invent one.

The scheduler and batch providers are trusted in-process callables. Keep provider configuration and file sources restricted to trusted code and storage. The current job store is in-memory and retains completed CAS results for idempotent replay during the process lifetime; it is not a persistent or access-controlled records store.

`POST /reports/upload` accepts multipart form data with a PDF field named `file` and an optional `password` field for encrypted PDFs. For example:

```bash
curl -X POST http://127.0.0.1:8000/reports/upload \
  -F 'file=@statement.pdf' \
  -F 'password=YOUR_PDF_PASSWORD'
```

Omit the password field for unencrypted PDFs. Passwords are passed to the PDF reader and are not included in the JSON response. The response includes `cas_data`, validation `errors`, `is_valid`, `matching_result`, `transaction_analysis`, and `switch_analysis`. When validation fails, the three downstream result fields are `null`. PDF, password, and parse errors return HTTP 400 with a descriptive `detail`.

### Fund matcher input and output

`match_funds(cas_data, reference_data=None)` accepts CAS data with a `schemes` list. Each scheme contains its original CAS fields, including optional `isin`, `scheme_code`, `scheme_code_namespace`, `folio`, and a finite positive `nav`. `reference_data` is an optional list of records with string `isin` and finite positive `nav` fields; scheme-code matching also requires `scheme_code` and `scheme_code_namespace`. Passing `None` loads `data/sample/arbitrage.csv`; passing an empty list explicitly supplies no reference records.

Matching first uses exact normalized ISINs (trimmed, uppercase). Only if the CAS ISIN is absent does it try exact scheme code, and only when both sides provide the same normalized `scheme_code_namespace`. A present but unmatched ISIN is never overridden by a scheme code. Scheme-code matches are rejected if AMC or plan details conflict when both sides provide those details. Multiple reference rows with the same code and namespace are ambiguous and cause a reference-data error when that fallback is needed.

A matched record includes `match_method: "ISIN"` or `"SCHEME_CODE"`, `match_status: "MATCHED"`, the original scheme in `cas_scheme`, its reference record, and the existing signed NAV difference. Unmatched entries retain the original CAS scheme fields and add `match_status: "UNMATCHED"` plus a `match_reason` code:

- `missing_isin`: the CAS holding has no ISIN and no usable scheme code while reference data is available.
- `isin_not_found`: the ISIN is not present in a nonempty reference index.
- `empty_reference_data`: the supplied reference list is empty, so identifier lookup cannot be performed.
- `scheme_code_namespace_missing`: a scheme code is present, but its namespace is absent.
- `scheme_code_not_found`: the code and namespace do not identify a reference record.
- `scheme_code_metadata_conflict`: the code points to a record with inconsistent AMC or plan details.

These outcomes mean the holding could not be matched to the current reference data; they do not establish that it is a non-arbitrage fund. Repeated ISINs in different folios remain separate CAS holdings. Results retain `matched`, `unmatched`, `total_schemes`, `matched_count`, and `unmatched_count`, where the two counts sum to the total.

The upload route currently runs `validate_cas()` before matching and skips downstream work when any validation error exists. Since missing ISIN is currently a validation error, scheme-code fallback is available to direct `match_funds()` callers but cannot yet rescue such a holding through `/reports/upload`. Integrating that path requires validation to preserve and report the missing-ISIN finding while distinguishing it from fatal financial or structural errors, then allow eligible holdings to reach matching without marking the CAS valid or weakening financial validation. The current parser and sample CSV also do not populate `scheme_code_namespace`; code matching through the API requires both sources to provide the same explicit namespace.

Example result for one matched and one unmatched holding:

```json
{
  "matched": [
    {
      "match_method": "ISIN",
      "match_status": "MATCHED",
      "cas_scheme": {
        "scheme_name": "Demo Arbitrage Fund - Direct Growth",
        "folio": "FOL-1001",
        "isin": "INF000ARB001",
        "opening_units": null,
        "closing_units": 10.0,
        "nav": 11.5,
        "valuation": 115.0,
        "transactions": []
      },
      "reference_fund": {
        "amc": "Demo AMC One",
        "scheme_name": "Demo Arbitrage Fund - Direct Growth",
        "isin": "INF000ARB001",
        "scheme_code": "800001",
        "nav": 11.23,
        "nav_date": "2026-12-12"
      },
      "nav_comparison": {
        "cas_nav": 11.5,
        "reference_nav": 11.23,
        "difference": 0.27
      }
    }
  ],
  "unmatched": [
    {
      "scheme_name": "Example Fund",
      "folio": "FOL-2002",
      "isin": "INF000UNKNOWN",
      "opening_units": null,
      "closing_units": 2.0,
      "nav": 10.0,
      "valuation": 20.0,
      "transactions": [],
      "match_status": "UNMATCHED",
      "match_reason": "isin_not_found"
    }
  ],
  "total_schemes": 2,
  "matched_count": 1,
  "unmatched_count": 1
}
```

## Tests

Install dependencies into the project virtual environment, then run:

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

The suite includes field-by-field parser checks, validation and analysis tests, PDF password and OCR rejection checks, and FastAPI `TestClient` integration tests for every synthetic fixture. Fixture generation and source-derived expected JSON are implemented in `scripts/make_synthetic_cas.py`.

Database tests default to an isolated in-memory SQLite database and do not connect to the configured PostgreSQL database. To run them against a dedicated disposable PostgreSQL test database, set `OWNBOOKS_TEST_DATABASE_URL`; never point it at a production or developer database.

### Synthetic fixture results

The end-to-end upload test currently has 12 cases; each passed in the project environment:

| Fixture | Expected pipeline behavior | Test result |
|---|---|---|
| `cas_demo` | Valid; matching and analysis run | Passed |
| `cas_multi_page` | Valid; multipage holdings processed | Passed |
| `cas_missing_isin` | Validation error; downstream stages skipped | Passed |
| `cas_duplicate_transaction` | Validation error; downstream stages skipped | Passed |
| `cas_password_protected` | Valid with the synthetic fixture password | Passed |
| `cas_opening_balance` | Valid; opening holdings included in valuation | Passed |
| `cas_different_layout` | Valid; alternate metadata and transaction layout | Passed |
| `cas_multiple_folios` | Valid; same-ISIN folios remain separate | Passed |
| `cas_switch_transactions` | Valid; internal switches excluded from external invested totals | Passed |
| `cas_invalid_values` | Financial validation error; downstream stages skipped | Passed |
| `cas_empty` | Valid empty statement; zero portfolio totals | Passed |
| `cas_scanned` | HTTP 400; OCR-required rejection | Passed |

These results describe generated synthetic documents only; they do not establish compatibility with real provider statements.

## Known limitations

- OCR is not available. Image-only and mixed scanned/text PDFs are rejected to avoid incomplete extraction.
- Layout coverage is limited to the synthetic cases and currently implemented structural patterns. Unsupported or ambiguous layouts are rejected.
- Fund matching uses the sample arbitrage CSV, which is not a production reference feed.
- The API response is not validated against `CASResponseSchema`; the schema and upload response currently describe different shapes.
- Synthetic fixture values and the fixture password are test data only.

## Current implementation boundary

The upload pipeline, reusable CAS processor, in-process batch processor, opt-in scheduler utility, matcher, transaction analysis, health checks, and synthetic fixture tests are present. The scheduler is not started or supplied with data providers by FastAPI startup. Batch jobs use process-local storage. Database models/migrations are not connected to the CAS pipeline. The output schema exists but its builder and upload integration are pending. Empty comparison, change detection, fund identification, and several other integration modules are scaffolds; see [architecture and integration status](docs/architecture.md) before depending on them.

Optional environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `MAX_PDF_UPLOAD_SIZE_BYTES` | `10485760` | Positive integer per-PDF upload limit. |
| `LOG_LEVEL` | `INFO` | Python logging level. |
| `CAS_SCHEDULER_ENABLED` | `false` | Opt into scheduler startup when a caller wires the scheduler. |
| `CAS_SCHEDULER_DAILY_TIME` | unset | Required by `DailyCASScheduler.start()` when enabled; 24-hour `HH:MM`. |
| `CAS_SCHEDULER_TIMEZONE` | `UTC` | APScheduler timezone when started. |
| `DATABASE_URL` | none | Required when importing `app.db.session` or running Alembic; not used by the HTTP request pipeline. |
| `OWNBOOKS_TEST_DATABASE_URL` | `sqlite://` test default | Optional dedicated disposable database for DB tests. |

The app reads its runtime settings from process environment variables. Copy `.env.example` to `.env` for local database/migration work; Pydantic Settings reads `.env` for database setup, while `.env.example` itself is only a template.

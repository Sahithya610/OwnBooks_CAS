# OwnBooks CAS Microservice

OwnBooks accepts Consolidated Account Statement (CAS) PDFs and extracts scheme holdings and transactions for validation and portfolio analysis.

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

No environment variables are currently required for the upload flow. Do not put real CAS passwords or credentials in source files or fixture expectations.

## API usage

`POST /reports/upload` accepts multipart form data with a PDF field named `file` and an optional `password` field for encrypted PDFs. For example:

```bash
curl -X POST http://127.0.0.1:8000/reports/upload \
  -F 'file=@statement.pdf' \
  -F 'password=YOUR_PDF_PASSWORD'
```

Omit the password field for unencrypted PDFs. Passwords are passed to the PDF reader and are not included in the JSON response. The response includes `cas_data`, validation `errors`, `is_valid`, `matching_result`, `transaction_analysis`, and `switch_analysis`. When validation fails, the three downstream result fields are `null`. PDF, password, and parse errors return HTTP 400 with a descriptive `detail`.

## Tests

Install dependencies into the project virtual environment, then run:

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

The suite includes field-by-field parser checks, validation and analysis tests, PDF password and OCR rejection checks, and FastAPI `TestClient` integration tests for every synthetic fixture. Fixture generation and source-derived expected JSON are implemented in `scripts/make_synthetic_cas.py`.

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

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

### Fund matcher input and output

`match_funds(cas_data, reference_data=None)` accepts CAS data with a `schemes` list. Each scheme contains its original CAS fields, including an optional `isin`, `folio`, and a finite positive `nav`. `reference_data` is an optional list of records with string `isin` and finite positive `nav` fields. Passing `None` loads `data/sample/arbitrage.csv`; passing an empty list explicitly supplies no reference records.

Matching uses exact normalized ISINs (trimmed, uppercase). A matched record includes `match_method: "ISIN"`, `match_status: "MATCHED"`, the original scheme in `cas_scheme`, its reference record, and the existing signed NAV difference. Unmatched entries retain the original CAS scheme fields and add `match_status: "UNMATCHED"` plus one of these `match_reason` codes:

- `missing_isin`: the CAS holding has no ISIN.
- `isin_not_found`: the ISIN is not present in a nonempty reference index.
- `empty_reference_data`: an ISIN is present but the supplied reference list is empty.

These outcomes mean the holding could not be matched to the current reference data; they do not establish that it is a non-arbitrage fund. Repeated ISINs in different folios remain separate CAS holdings. Results retain `matched`, `unmatched`, `total_schemes`, `matched_count`, and `unmatched_count`, where the two counts sum to the total.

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

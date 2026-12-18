import csv
import json
import math
from pathlib import Path

from app.extraction.cas_validator import validate_financial_data


class FundMatcherError(ValueError):
    """Base class for safe-to-handle matching input and reference errors."""


class InvalidCASDataError(FundMatcherError):
    """Raised when CAS records are malformed or financially invalid."""


class ReferenceDataError(FundMatcherError):
    """Raised when reference records cannot be read or validated."""


def _require_json_safe(value, error_type, context):
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, OverflowError) as exc:
        raise error_type(
            f"{context} must contain only finite JSON-compatible values"
        ) from exc


def _validate_cas_structure(cas_data):
    if not isinstance(cas_data, dict):
        raise InvalidCASDataError("CAS data must be a dictionary")
    if "schemes" not in cas_data:
        raise InvalidCASDataError("CAS data is missing the 'schemes' list")

    schemes = cas_data["schemes"]
    if not isinstance(schemes, list):
        raise InvalidCASDataError("CAS 'schemes' must be a list")

    for scheme_index, scheme in enumerate(schemes, start=1):
        if not isinstance(scheme, dict):
            raise InvalidCASDataError(
                f"CAS scheme {scheme_index} must be a dictionary"
            )
        for field in ("isin", "scheme_name", "scheme_code", "amc", "folio"):
            value = scheme.get(field)
            if value is not None and not isinstance(value, str):
                raise InvalidCASDataError(
                    f"CAS scheme {scheme_index} field '{field}' must be a string or null"
                )
        for field in ("opening_units", "closing_units", "nav", "valuation"):
            if isinstance(scheme.get(field), bool):
                raise InvalidCASDataError(
                    f"CAS scheme {scheme_index} field '{field}' must be numeric, not boolean"
                )

        transactions = scheme.get("transactions", [])
        if not isinstance(transactions, list):
            raise InvalidCASDataError(
                f"CAS scheme {scheme_index} field 'transactions' must be a list"
            )
        for transaction_index, transaction in enumerate(transactions, start=1):
            if not isinstance(transaction, dict):
                raise InvalidCASDataError(
                    f"CAS scheme {scheme_index} transaction {transaction_index} "
                    "must be a dictionary"
                )
            if not isinstance(transaction.get("type"), str):
                raise InvalidCASDataError(
                    f"CAS scheme {scheme_index} transaction {transaction_index} "
                    "field 'type' must be a string"
                )
            if "date" in transaction and not isinstance(transaction["date"], str):
                raise InvalidCASDataError(
                    f"CAS scheme {scheme_index} transaction {transaction_index} "
                    "field 'date' must be a string"
                )
            for field in ("amount", "units", "nav"):
                if isinstance(transaction.get(field), bool):
                    raise InvalidCASDataError(
                        f"CAS scheme {scheme_index} transaction {transaction_index} "
                        f"field '{field}' must be numeric, not boolean"
                    )
    financial_errors = validate_financial_data(cas_data)
    if financial_errors:
        raise InvalidCASDataError(
            "Invalid CAS financial data: " + "; ".join(financial_errors)
        )
    for scheme_index, scheme in enumerate(schemes, start=1):
        _require_json_safe(
            scheme, InvalidCASDataError, f"CAS scheme {scheme_index}"
        )


def load_reference_data(csv_path):
    """Read reference rows from CSV and normalize their column names."""
    try:
        csv_path = Path(csv_path)
        if not csv_path.exists():
            raise ReferenceDataError(f"Reference CSV does not exist: {csv_path}")

        with csv_path.open("r", newline="", encoding="utf-8-sig") as file:
            reader = csv.DictReader(
                (line for line in file if line.strip()), strict=True
            )

            if not reader.fieldnames:
                raise ReferenceDataError(f"CSV has no header row: {csv_path}")

            normalized_headers = [
                (header or "").strip().lower().lstrip("\ufeff")
                for header in reader.fieldnames
            ]
            if len(set(normalized_headers)) != len(normalized_headers):
                raise ReferenceDataError(
                    f"CSV contains duplicate headers after normalization: {csv_path}"
                )

            missing_headers = {"isin", "nav"} - set(normalized_headers)
            if missing_headers:
                raise ReferenceDataError(
                    f"CSV is missing required column(s): "
                    f"{', '.join(sorted(missing_headers))}"
                )

            reader.fieldnames = normalized_headers
            reference_data = []
            for line_number, row in enumerate(reader, start=2):
                if None in row or any(value is None for value in row.values()):
                    raise ReferenceDataError(
                        f"Malformed CSV row at line {line_number}: "
                        "incorrect number of columns"
                    )
                reference_data.append({
                    key: value.strip() if isinstance(value, str) else ""
                    for key, value in row.items()
                })

    except ReferenceDataError:
        raise
    except (OSError, csv.Error, UnicodeError, TypeError, ValueError) as exc:
        raise ReferenceDataError(
            f"Unable to read reference CSV: {csv_path if 'csv_path' in locals() else '<invalid path>'}"
        ) from exc

    if not reference_data:
        raise ReferenceDataError(f"CSV contains no valid fund records: {csv_path}")
    return reference_data


def build_reference_index(reference_data):
    """Validate reference records and index copied, normalized rows by ISIN."""
    if not isinstance(reference_data, (list, tuple)):
        raise ReferenceDataError("Reference data must be a list of records")

    fund_lookup = {}
    for row_number, fund in enumerate(reference_data, start=1):
        if not isinstance(fund, dict):
            raise ReferenceDataError(
                f"Reference record {row_number} must be a dictionary"
            )

        normalized_fund = {}
        for key, value in fund.items():
            if not isinstance(key, str):
                raise ReferenceDataError(
                    f"Reference record {row_number} contains a non-string field name"
                )
            normalized_key = key.strip().lower().lstrip("\ufeff")
            if not normalized_key or normalized_key in normalized_fund:
                raise ReferenceDataError(
                    f"Reference record {row_number} has duplicate or empty field names"
                )
            normalized_fund[normalized_key] = value.strip() if isinstance(value, str) else value

        missing_fields = {"isin", "nav"} - set(normalized_fund)
        if missing_fields:
            raise ReferenceDataError(
                f"Reference record {row_number} is missing required field(s): "
                f"{', '.join(sorted(missing_fields))}"
            )
        raw_isin = normalized_fund.get("isin")
        if not isinstance(raw_isin, str):
            raise ReferenceDataError(
                f"Reference record {row_number} field 'isin' must be a string"
            )
        isin = raw_isin.strip().upper()
        if not isin:
            raise ReferenceDataError(f"Reference record {row_number} has an empty ISIN")

        try:
            raw_nav = normalized_fund.get("nav")
            if isinstance(raw_nav, bool):
                raise ValueError
            nav = float(raw_nav)
            if not math.isfinite(nav) or nav <= 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError) as exc:
            raise ReferenceDataError(
                f"Reference record {row_number} has an invalid NAV"
            ) from exc

        if isin in fund_lookup:
            raise ReferenceDataError(f"Duplicate ISIN found: {isin}")

        normalized_fund["isin"] = isin
        normalized_fund["nav"] = nav
        _require_json_safe(
            normalized_fund, ReferenceDataError,
            f"Reference record {row_number}",
        )
        fund_lookup[isin] = normalized_fund

    return fund_lookup


def match_funds(cas_data, reference_data=None):
    """Match CAS schemes against supplied reference rows or the sample CSV."""
    _validate_cas_structure(cas_data)
    schemes = cas_data["schemes"]
    if not schemes:
        return {
            "matched": [],
            "unmatched": [],
            "total_schemes": 0,
            "matched_count": 0,
            "unmatched_count": 0,
        }

    if reference_data is None:
        csv_path = (
            Path(__file__).resolve().parents[2]
            / "data"
            / "sample"
            / "arbitrage.csv"
        )
        reference_data = load_reference_data(csv_path)

    try:
        fund_lookup = build_reference_index(reference_data)
    except ReferenceDataError:
        raise
    except (TypeError, ValueError, OverflowError) as exc:
        raise ReferenceDataError("Reference data is malformed") from exc
    empty_reference_data = not fund_lookup
    matched = []
    unmatched = []

    for scheme in schemes:
        isin = str(scheme.get("isin") or "").strip().upper()
        if isin not in fund_lookup:
            if not isin:
                reason = "missing_isin"
            elif empty_reference_data:
                reason = "empty_reference_data"
            else:
                reason = "isin_not_found"

            unmatched_scheme = dict(scheme)
            unmatched_scheme["match_status"] = "UNMATCHED"
            unmatched_scheme["match_reason"] = reason
            unmatched.append(unmatched_scheme)
            continue

        reference_fund = fund_lookup[isin]
        try:
            cas_nav = float(scheme["nav"])
            if not math.isfinite(cas_nav) or cas_nav <= 0:
                raise ValueError
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise ValueError(
                f"Invalid CAS NAV for scheme: {scheme.get('scheme_name', 'Unknown')}"
            ) from exc

        reference_nav = reference_fund["nav"]
        matched.append({
            "match_method": "ISIN",
            "match_status": "MATCHED",
            "cas_scheme": scheme,
            "reference_fund": reference_fund,
            "nav_comparison": {
                "cas_nav": cas_nav,
                "reference_nav": reference_nav,
                "difference": round(cas_nav - reference_nav, 4),
            },
        })

    return {
        "matched": matched,
        "unmatched": unmatched,
        "total_schemes": len(schemes),
        "matched_count": len(matched),
        "unmatched_count": len(unmatched),
    }

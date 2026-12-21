import csv
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path

from app.extraction.cas_validator import validate_financial_data
from app.identification.fund_identifier import identify_fund, metadata_conflicts
from app.normalization.normalize import normalize_scheme_code, normalize_text


class FundMatcherError(ValueError):
    """Base class for safe-to-handle matching input and reference errors."""


class InvalidCASDataError(FundMatcherError):
    """Raised when CAS records are malformed or financially invalid."""


class ReferenceDataError(FundMatcherError):
    """Raised when reference records cannot be read or validated."""


class ReferenceMatchIndex:
    """Validated reference lookup tables reusable across multiple CAS reports."""

    def __init__(self, funds_by_isin, funds_by_scheme_code):
        self.funds_by_isin = funds_by_isin
        self.funds_by_scheme_code = funds_by_scheme_code


def _normalize_scheme_code(value):
    return normalize_scheme_code(value) or ""


def _normalize_namespace(value):
    return (normalize_text(value) or "").casefold()


def _require_json_safe(value, error_type, context):
    try:
        def encode_decimal(item):
            if isinstance(item, Decimal):
                return str(item)
            raise TypeError(f"Unsupported value type: {type(item).__name__}")

        json.dumps(value, allow_nan=False, default=encode_decimal)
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
        for field in (
            "isin", "scheme_name", "scheme_code", "scheme_code_namespace",
            "plan", "amc", "folio",
        ):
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

        for field in ("scheme_code", "scheme_code_namespace", "amc", "plan", "scheme_name"):
            value = normalized_fund.get(field)
            if value is not None and not isinstance(value, str):
                raise ReferenceDataError(
                    f"Reference record {row_number} field '{field}' must be a string or null"
                )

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
            nav = Decimal(str(raw_nav))
            if not nav.is_finite() or nav <= 0:
                raise ValueError
        except (InvalidOperation, TypeError, ValueError, OverflowError) as exc:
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


def _build_scheme_code_index(reference_index):
    """Index only reference codes with an explicit, nonempty namespace."""
    code_index = {}
    for fund in reference_index.values():
        code = _normalize_scheme_code(fund.get("scheme_code"))
        namespace = _normalize_namespace(fund.get("scheme_code_namespace"))
        if not code or not namespace:
            continue

        key = (namespace, code)
        code_index.setdefault(key, []).append(fund)
    return code_index


def build_reference_match_index(reference_data):
    """Validate reference records and prepare both exact-match indexes once."""
    try:
        isin_index = build_reference_index(reference_data)
    except ReferenceDataError:
        raise
    except (TypeError, ValueError, OverflowError) as exc:
        raise ReferenceDataError("Reference data is malformed") from exc
    return ReferenceMatchIndex(isin_index, _build_scheme_code_index(isin_index))


def load_default_reference_data():
    """Load the matcher's bundled reference CSV."""
    csv_path = (
        Path(__file__).resolve().parents[2]
        / "data"
        / "sample"
        / "arbitrage.csv"
    )
    return load_reference_data(csv_path)


def match_funds(cas_data, reference_data=None, *, reference_index=None):
    """Match CAS schemes against supplied reference rows or the sample CSV."""
    if reference_data is not None and reference_index is not None:
        raise ValueError("Supply reference_data or reference_index, not both")
    if reference_index is not None and not isinstance(reference_index, ReferenceMatchIndex):
        raise TypeError("reference_index must be built by build_reference_match_index")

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

    if reference_index is None:
        if reference_data is None:
            reference_data = load_default_reference_data()
        reference_index = build_reference_match_index(reference_data)

    fund_lookup = reference_index.funds_by_isin
    scheme_code_lookup = reference_index.funds_by_scheme_code
    reference_funds = list(fund_lookup.values())
    empty_reference_data = not fund_lookup
    matched = []
    unmatched = []

    for scheme in schemes:
        isin = str(scheme.get("isin") or "").strip().upper()
        match_method = "ISIN"
        match_confidence = 100.0
        match_assumption = False
        reference_fund = fund_lookup.get(isin) if isin else None
        reason = None

        # A present but unmatched ISIN is authoritative: scheme code must not
        # override it. Scheme-code matching is only a fallback for absent ISINs.
        if reference_fund is None:
            code = _normalize_scheme_code(scheme.get("scheme_code"))
            namespace = _normalize_namespace(scheme.get("scheme_code_namespace"))
            if not fund_lookup:
                reason = "empty_reference_data"
            elif isin:
                reason = "isin_not_found"
            elif not code:
                identification = identify_fund(scheme, reference_funds)
                if identification["fund"] is None:
                    reason = identification["reason"]
                    if reason == "reference_names_missing":
                        reason = "missing_isin"
                else:
                    reference_fund = identification["fund"]
                    match_method = "FUZZY_NAME"
                    match_confidence = identification["match"].confidence
                    match_assumption = identification["match"].assumption
            elif not namespace:
                reason = "scheme_code_namespace_missing"
            else:
                code_matches = scheme_code_lookup.get((namespace, code), [])
                if len(code_matches) > 1:
                    raise ReferenceDataError(
                        f"Ambiguous scheme code {code!r} in namespace {namespace!r}"
                    )
                if not code_matches:
                    reason = "scheme_code_not_found"
                elif metadata_conflicts(scheme, code_matches[0]):
                    reason = "scheme_code_metadata_conflict"
                else:
                    reference_fund = code_matches[0]
                    match_method = "SCHEME_CODE"

        if reference_fund is None:
            unmatched_scheme = dict(scheme)
            unmatched_scheme["match_status"] = "UNMATCHED"
            unmatched_scheme["match_reason"] = reason
            unmatched.append(unmatched_scheme)
            continue

        try:
            raw_cas_nav = scheme["nav"]
            if isinstance(raw_cas_nav, bool):
                raise ValueError
            cas_nav = Decimal(str(raw_cas_nav))
            if not cas_nav.is_finite() or cas_nav <= 0:
                raise ValueError
        except (InvalidOperation, ValueError, TypeError, KeyError, OverflowError) as exc:
            raise ValueError(
                f"Invalid CAS NAV for scheme: {scheme.get('scheme_name', 'Unknown')}"
            ) from exc

        reference_nav = reference_fund["nav"]
        matched.append({
            "match_method": match_method,
            "match_status": "MATCHED",
            "match_confidence": match_confidence,
            "match_assumption": match_assumption,
            "cas_scheme": scheme,
            "reference_fund": reference_fund,
            "nav_comparison": {
                "cas_nav": cas_nav,
                "reference_nav": reference_nav,
                "difference": cas_nav - reference_nav,
            },
        })

    return {
        "matched": matched,
        "unmatched": unmatched,
        "total_schemes": len(schemes),
        "matched_count": len(matched),
        "unmatched_count": len(unmatched),
    }

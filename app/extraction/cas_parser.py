import re
from datetime import date, datetime
import math


class CASParseError(ValueError):
    """Raised when a CAS document is blank, malformed, or unsupported."""


NUMBER_PATTERN = re.compile(r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
DATE_PATTERN = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}[-/]\d{1,2}[-/]\d{4}|"
    r"\d{1,2}[-/][A-Za-z]{3}[-/]\d{4}|\d{1,2}\s+[A-Za-z]{3}\s+\d{4})\b"
)
HEADER_LABELS = {
    "date": "date", "transactiondate": "date",
    "type": "type", "transactiontype": "type",
    "amount": "amount", "transactionamount": "amount",
    "units": "units", "unit": "units",
    "nav": "nav", "price": "nav",
}


def _new_scheme():
    return {
        "amc": None,
        "scheme_name": None,
        "scheme_code": None,
        "isin": None,
        "folio": None,
        "opening_units": None,
        "closing_units": None,
        "nav": None,
        "valuation": None,
        "transactions": [],
    }


def _extract_transactions(lines):
    column_order = next(
        (order for line in lines if (order := _transaction_header_order(line))),
        ["date", "type", "amount", "units", "nav"],
    )
    transactions = []
    in_transaction_history = False
    for line in lines:
        if line.casefold() == "transaction history":
            in_transaction_history = True
            continue
        if _transaction_header_order(line):
            in_transaction_history = True
            continue

        try:
            parsed = _parse_transaction_line(line, column_order)
        except ValueError as exc:
            raise CASParseError(str(exc)) from exc
        if parsed is not None:
            transactions.append(parsed)
        elif (
            (in_transaction_history and "transaction" in line.casefold())
            or _looks_like_unparsed_transaction(line)
        ):
            raise CASParseError(f"Malformed transaction line: {line!r}")
    return transactions


def _looks_like_unparsed_transaction(line):
    if re.search(
        r"\b(?:purchase|redemption|sip|switch|transfer|dividend|bonus)\b",
        line,
        re.IGNORECASE,
    ):
        return True
    if re.search(r"\b(?:opening|closing)\s+units\b|\bnav\s+date\b|\bstatement\s+period\b", line, re.IGNORECASE):
        return False
    return bool(DATE_PATTERN.search(line) and len(line.split()) >= 5)


def _parse_transaction_line(line, column_order):
    date_match = DATE_PATTERN.search(line)
    if not date_match:
        return None

    numeric_columns = [name for name in column_order if name not in ("date", "type")]
    before_date = line[:date_match.start()].strip(" |,:;")
    after_date = line[date_match.end():].strip(" |,:;")
    if column_order.index("type") < column_order.index("date"):
        transaction_type = before_date
        raw_values = after_date.split()
    else:
        fields = after_date.split()
        if len(fields) < len(numeric_columns) + 1:
            return None
        transaction_type = " ".join(fields[:-len(numeric_columns)])
        raw_values = fields[-len(numeric_columns):]

    transaction_type = " ".join(transaction_type.split())
    if not transaction_type or len(raw_values) != len(numeric_columns):
        return None

    values = {}
    for name, value in zip(numeric_columns, raw_values):
        try:
            values[name] = float(value.replace(",", ""))
        except ValueError:
            # Preserve malformed source values so validation can identify them.
            values[name] = value

    return {
        "date": _normalize_transaction_date(date_match.group()),
        "type": transaction_type,
        "amount": values["amount"],
        "units": values["units"],
        "nav": values["nav"],
    }


def _transaction_header_order(line):
    tokens = re.findall(r"[A-Za-z]+", line.casefold())
    labels = []
    index = 0
    while index < len(tokens):
        if index + 1 < len(tokens) and tokens[index] == "transaction":
            label = HEADER_LABELS.get("transaction" + tokens[index + 1])
            if label is None:
                return None
            labels.append(label)
            index += 2
            continue
        label = HEADER_LABELS.get(tokens[index])
        if label is None:
            return None
        labels.append(label)
        index += 1
    if len(labels) == 5 and set(labels) == {"date", "type", "amount", "units", "nav"}:
        return labels
    return None


def _normalize_transaction_date(value):
    for date_format in (
        "%d-%m-%Y", "%Y-%m-%d", "%d-%b-%Y", "%d/%b/%Y",
        "%d/%m/%Y", "%d %b %Y",
    ):
        try:
            return datetime.strptime(value, date_format).strftime("%d-%m-%Y")
        except ValueError:
            pass
    raise CASParseError(f"Unsupported transaction date format: {value!r}")


def _set_metadata_from_line(scheme, line):
    """Read metadata from either a field row or compact, combined rows."""
    match = re.search(r"\bScheme\s+Code\s*:?\s*(.+?)(?=\s+AMC\b|$)", line, re.IGNORECASE)
    if match:
        scheme["scheme_code"] = match.group(1).strip()

    match = re.search(r"\bCode\s*:?\s*(.+?)(?=\s+AMC\b|$)", line, re.IGNORECASE)
    if match and scheme["scheme_code"] is None:
        scheme["scheme_code"] = match.group(1).strip()

    match = re.search(r"\bAMC\s*:?\s*(.+?)\s*$", line, re.IGNORECASE)
    if match:
        scheme["amc"] = match.group(1).strip()

    match = re.search(r"(?:^|\s)ISIN\s*:?\s*([A-Za-z0-9-]*)", line, re.IGNORECASE)
    if match:
        scheme["isin"] = (match.group(1) or "").strip()

    match = re.search(
        r"\bFolio\s*:?\s*(.+?)(?=\s+(?:ISIN|Opening\s+Units|Closing\s+Units|"
        r"Scheme\s+Code|Code|NAV|Valuation)\b\s*:?|$)",
        line,
        re.IGNORECASE,
    )
    if match:
        scheme["folio"] = match.group(1).strip().rstrip(":")

    date_match = DATE_PATTERN.search(line)
    transaction_values = []
    if date_match:
        transaction_remainder = line[:date_match.start()] + line[date_match.end():]
        transaction_values = NUMBER_PATTERN.findall(transaction_remainder)
    if _transaction_header_order(line) or (date_match and len(transaction_values) == 3):
        return

    numeric_labels = r"Opening\s+Units|Closing\s+Units|NAV|Valuation|ISIN|Folio|Scheme\s+Code|Code|AMC"
    for label, key in (
        ("Opening Units", "opening_units"),
        ("Closing Units", "closing_units"),
        ("NAV", "nav"),
        ("Valuation", "valuation"),
    ):
        match = re.search(
            rf"\b{label}\b\s*:?\s*(.*?)(?=\s+(?:{numeric_labels})\b\s*:?|$)",
            line,
            re.IGNORECASE,
        )
        if match:
            raw_value = match.group(1).strip()
            if key == "nav" and raw_value.casefold().startswith("date"):
                continue
            if not raw_value:
                scheme[key] = ""
            else:
                try:
                    value = float(raw_value.replace(",", ""))
                except (TypeError, ValueError, OverflowError):
                    # Preserve malformed source text for financial validation.
                    scheme[key] = raw_value
                else:
                    scheme[key] = value if math.isfinite(value) else raw_value


def _validate_tabular_numeric_fields(scheme):
    labels = {
        "closing_units": "Closing Units",
        "nav": "NAV",
        "valuation": "Valuation",
    }
    for field, label in labels.items():
        value = scheme[field]
        if value is None:
            raise CASParseError(
                f"Missing required numeric field '{label}' in scheme "
                f"'{scheme['scheme_name']}'"
            )
        if value == "":
            raise CASParseError(
                f"Missing numeric value for '{label}' in scheme "
                f"'{scheme['scheme_name']}'"
            )
        if isinstance(value, bool):
            raise CASParseError(
                f"Invalid numeric value for '{label}' in scheme "
                f"'{scheme['scheme_name']}': {value!r}"
            )
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise CASParseError(
                f"Invalid numeric value for '{label}' in scheme "
                f"'{scheme['scheme_name']}': {value!r}"
            ) from exc
        if not math.isfinite(number):
            raise CASParseError(
                f"Invalid non-finite value for '{label}' in scheme "
                f"'{scheme['scheme_name']}': {value!r}"
            )


def _validate_scheme_headings(lines, start):
    if start < 2:
        raise CASParseError(
            "Malformed scheme section: 'Field Details' must be preceded "
            "by an AMC name and scheme name"
        )
    headings = (lines[start - 2].casefold(), lines[start - 1].casefold())
    report_headings = {
        "consolidated account statement", "investor details", "field details",
        "transaction history",
    }
    non_scheme_prefixes = (
        "investor name:", "pan:", "email:", "statement period:",
        "scheme code", "isin", "folio", "closing units", "nav", "valuation",
    )
    if any(
        heading in report_headings or heading.startswith(non_scheme_prefixes)
        for heading in headings
    ):
        raise CASParseError(
            "Malformed scheme section: expected an AMC name and scheme name "
            "before 'Field Details'"
        )


def _parse_tabular_layout(lines):
    """Parse the established Field/Details layout, retaining its field behavior."""
    field_indices = [i for i, line in enumerate(lines) if line == "Field Details"]
    schemes = []

    for index, start in enumerate(field_indices):
        _validate_scheme_headings(lines, start)
        next_start = field_indices[index + 1] if index + 1 < len(field_indices) else len(lines)
        end = next_start - 2 if index + 1 < len(field_indices) else next_start
        section = lines[start:end]
        scheme = _new_scheme()
        # In the established table layout these two headings immediately precede
        # the metadata table; keep the existing interpretation intact.
        scheme["amc"] = lines[start - 2]
        scheme["scheme_name"] = lines[start - 1]

        for line in section:
            _set_metadata_from_line(scheme, line)

        _validate_tabular_numeric_fields(scheme)
        scheme["transactions"] = _extract_transactions(section)
        schemes.append(scheme)
    return schemes


def _is_compact_table_header(line):
    return _transaction_header_order(line) is not None


def _scheme_heading(lines, start, folio_index):
    heading_lines = [
        line for line in lines[start:folio_index]
        if not re.search(
            r"\b(?:Folio|ISIN|Scheme\s+Code|Code|Opening\s+Units|Closing\s+Units|NAV|Valuation)\s*:?",
            line,
            re.IGNORECASE,
        )
    ]

    scheme_name_parts = []
    amc_parts = []
    for line in heading_lines:
        if line.startswith("Scheme Name:"):
            scheme_name_parts.append(line.split(":", 1)[1].strip())
        elif line.startswith("AMC:"):
            amc_parts.append(line.split(":", 1)[1].strip())
        elif "|" in line:
            left, right = line.split("|", 1)
            scheme_name_parts.append(left.strip())
            amc_parts.append(right.strip())
        elif amc_parts:
            # PDF text extraction commonly wraps the AMC onto its own line.
            amc_parts.append(line.strip())
        else:
            scheme_name_parts.append(line.strip())

    return " ".join(scheme_name_parts).strip() or None, " ".join(amc_parts).strip() or None


def _parse_compact_layout(lines):
    folio_indices = [
        i for i, line in enumerate(lines)
        if re.search(r"\bFolio\b", line, re.IGNORECASE)
    ]
    if not folio_indices:
        raise CASParseError("Compact CAS layout has no folio markers")
    starts = []
    for index, folio_index in enumerate(folio_indices):
        if index == 0:
            investor_end = max(
                (i for i, line in enumerate(lines[:folio_index])
                 if line.startswith(("Investor Name:", "PAN:", "Statement Period:"))),
                default=-1,
            )
            starts.append(investor_end + 1)
            continue

        previous_folio = folio_indices[index - 1]
        preceding_segment = lines[previous_folio:folio_index]
        column_order = next(
            (order for line in preceding_segment if (order := _transaction_header_order(line))),
            ["date", "type", "amount", "units", "nav"],
        )
        transaction_indices = [
            i for i in range(previous_folio, folio_index)
            if _parse_transaction_line(lines[i], column_order) is not None
        ]
        if transaction_indices:
            starts.append(transaction_indices[-1] + 1)
            continue

        heading_indices = [
            i for i in range(previous_folio + 1, folio_index)
            if lines[i].startswith("Scheme Name:") or "|" in lines[i]
        ]
        if heading_indices:
            starts.append(heading_indices[-1])
            continue
        raise CASParseError(
            f"Ambiguous compact CAS layout before folio marker at line {folio_index + 1}"
        )

    schemes = []
    for index, folio_index in enumerate(folio_indices):
        start = starts[index]
        end = starts[index + 1] if index + 1 < len(starts) else len(lines)
        section = lines[start:end]
        scheme_name, heading_amc = _scheme_heading(lines, start, folio_index)
        scheme = _new_scheme()
        scheme["scheme_name"] = scheme_name
        scheme["amc"] = heading_amc

        for line in section:
            if scheme["amc"] and re.match(r"^AMC\s*:", line, re.IGNORECASE):
                continue
            _set_metadata_from_line(scheme, line)

        scheme["transactions"] = _extract_transactions(section)
        schemes.append(scheme)
    _validate_parsed_holdings(schemes)
    return schemes


def _validate_parsed_holdings(schemes):
    if not schemes:
        raise CASParseError("Recognized CAS layout contains no scheme holdings")
    for index, scheme in enumerate(schemes, start=1):
        if not scheme["scheme_name"] or not scheme["folio"]:
            raise CASParseError(
                f"Incomplete scheme holding at position {index}: "
                f"scheme_name={scheme['scheme_name']!r}, folio={scheme['folio']!r}"
            )


def _statement_period(lines):
    for line in lines:
        match = re.match(r"\s*Statement\s+Period\s*:\s*(.+)$", line, re.IGNORECASE)
        if not match:
            continue
        value = match.group(1).strip()
        dates = DATE_PATTERN.findall(value)
        if len(dates) >= 2:
            start = datetime.strptime(_normalize_transaction_date(dates[0]), "%d-%m-%Y")
            end = datetime.strptime(_normalize_transaction_date(dates[1]), "%d-%m-%Y")
            return {
                "start": start.date().isoformat(),
                "end": end.date().isoformat(),
            }
        return {"raw": value}
    return None


def _is_empty_cas_statement(lines, cas_data):
    normalized_text = " ".join(lines).casefold()
    has_statement_title = bool(re.search(
        r"consolidated\s+(?:account\s+)?statement|statement\s+of\s+account",
        normalized_text,
    ))
    # Externally supplied or partially built dictionaries may omit the
    # statement-period key; treat that as absent information, never as proof
    # of a valid empty statement.
    statement_period = (
        cas_data.get("statement_period") if isinstance(cas_data, dict) else None
    )
    has_statement_information = statement_period is not None
    has_holding_markers = any(
        line == "Field Details"
        or re.search(r"\b(?:Folio|ISIN|Scheme\s+Code|Scheme\s+Name|AMC)\b", line, re.IGNORECASE)
        or _transaction_header_order(line)
        for line in lines
    )
    return has_statement_title and has_statement_information and not has_holding_markers


def parse_cas_text(text):
    """Parse supported CAS layouts and preserve invalid compact values for validation.

    Raises ``CASParseError`` for blank text, malformed structure or transaction
    rows, invalid required numeric values in the legacy tabular layout, and
    unsupported documents. It subclasses ``ValueError`` for API compatibility.
    """
    if not isinstance(text, str):
        raise CASParseError("Blank document: CAS input must be text")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise CASParseError("Blank document: empty or no extractable PDF text")

    cas_data = {
        "investor_name": None,
        "pan": None,
        "statement_period": None,
        "schemes": [],
    }

    for line in lines:
        if line.startswith("Investor Name:"):
            cas_data["investor_name"] = line.split(":", 1)[1].strip()
        elif line.startswith("PAN:"):
            cas_data["pan"] = line.split(":", 1)[1].strip()
    cas_data["statement_period"] = _statement_period(lines)

    # Structural markers select the parser; text without either layout remains
    # a valid, empty parse result instead of being interpreted speculatively.
    if any(line == "Field Details" for line in lines):
        cas_data["schemes"] = _parse_tabular_layout(lines)
        _validate_parsed_holdings(cas_data["schemes"])
    elif any(_is_compact_table_header(line) for line in lines):
        cas_data["schemes"] = _parse_compact_layout(lines)
    elif _is_empty_cas_statement(lines, cas_data):
        return cas_data
    elif any(line for line in lines):
        raise CASParseError("Unsupported or unrecognized CAS layout: no structural markers found")

    return cas_data


def statement_completeness_evidence(text, cas_data):
    """Return parser-supported completeness evidence as ``bool`` or ``None``.

    A parsed statement is considered structurally complete only when it uses a
    recognized holdings layout, or the parser's explicit empty-statement
    branch, and includes a valid statement period. The caller must also apply
    validation errors before declaring the snapshot complete. Unknown text or
    externally supplied parser output produces ``None`` rather than assuming
    completeness from a successful function call.
    """
    if not isinstance(text, str) or not isinstance(cas_data, dict):
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    schemes = cas_data.get("schemes")
    if not isinstance(schemes, list):
        return None

    recognized_holdings_layout = bool(schemes) and (
        any(line == "Field Details" for line in lines)
        or any(_is_compact_table_header(line) for line in lines)
    )
    recognized_empty_layout = not schemes and _is_empty_cas_statement(lines, cas_data)
    if not recognized_holdings_layout and not recognized_empty_layout:
        return None

    period = cas_data.get("statement_period")
    if not isinstance(period, dict):
        return False
    start = period.get("start")
    end = period.get("end")
    if not isinstance(start, str) or not isinstance(end, str):
        return False
    try:
        date.fromisoformat(start)
        date.fromisoformat(end)
    except ValueError:
        return False
    return True

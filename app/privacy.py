"""Redaction helpers for persisted and public CAS processing payloads."""

import re
from typing import Any


_SENSITIVE_KEYS = {
    "pan",
    "normalized_pan",
    "investor_name",
    "normalized_investor_name",
    "folio",
    "normalized_folio",
    "email",
    "normalized_email",
    "mobile",
    "phone",
    "password",
    "pdf_password",
    "investor_ref",
}
_MESSAGE_KEYS = {
    "filename",
    "errors",
    "warnings",
    "message",
    "detail",
    "reason",
    "match_reason",
    "assumption",
    "description",
    "error_message",
}
# Indian PAN format; matched independently of collected payload values so a
# PAN embedded in any free-text message field is still scrubbed.
_PAN_TEXT_PATTERN = re.compile(r"(?<![A-Za-z0-9])[A-Z]{5}\d{4}[A-Z](?![A-Za-z0-9])", re.IGNORECASE)
# Raw folio identifiers embedded in free text. CAS folios commonly appear as
# "folio FOL10100", "Folio: 12345678", "folio 87654321/2" or a bare
# "FOL-20001" token. The labeled form keeps the harmless label word and
# replaces only the identifier value; the bare form requires the FOL prefix
# followed by a digit so fund names, ISINs and plain amounts stay intact.
_FOLIO_LABELED_TEXT_PATTERN = re.compile(
    r"(?i)(\bfolio\b[\s:#!.,()]*[\"']?\s*)"
    r"(?:FOL[\dA-Za-z/-]*|\d[\dA-Za-z/-]{3,})"
)
_FOLIO_CODE_TEXT_PATTERN = re.compile(
    r"(?i)(?<![A-Za-z0-9])FOL[-/ ]?\d[\dA-Za-z/-]*(?![A-Za-z0-9])"
)
# Investor names embedded in free text. CAS messages introduce them with the
# label word "investor" (for example "Investor Avery Example PAN ... needs
# review"). Only the label word is matched case-insensitively (scoped flag);
# the name tokens themselves stay case-sensitive: each token is either a
# Title-case word (uppercase start, lowercase continuation) or an initial
# like "A.". All-caps markers such as "PAN" and lowercase words therefore
# terminate the name instead of being captured with it.
_INVESTOR_LABELED_TEXT_PATTERN = re.compile(
    r"(?i:\binvestor\b)[\s:,]*(?P<name>"
    r"(?:[A-Z][a-z][A-Za-z'.-]*|[A-Z]\.)"
    r"(?:\s+(?:[A-Z][a-z][A-Za-z'.-]*|[A-Z]\.)){0,4}"
    r")"
)


def redact_filename(filename: str) -> str:
    """Use a neutral filename when the basename contains a known identifier."""
    if any(pattern.search(filename) for pattern in (
        _PAN_TEXT_PATTERN, _FOLIO_CODE_TEXT_PATTERN, _FOLIO_LABELED_TEXT_PATTERN
    )):
        return "statement.pdf"
    return filename


def validate_investor_ref(value: Any) -> str:
    """Validate a trusted resolver's opaque ID against the report column."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("investor_ref must be a nonempty opaque string")
    value = value.strip()
    if len(value) > 100 or not value.isprintable():
        raise ValueError("Invalid investor_ref format")
    if _PAN_TEXT_PATTERN.search(value):
        raise ValueError("Raw PAN values cannot be stored as investor_ref")
    return value


def redact_sensitive_cas_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a shape-preserving payload with raw investor identifiers removed.

    Sensitive source fields remain present with ``None`` for compatibility.
    The hashed ``folio_hash`` field is intentionally retained for historical
    comparison. Known raw values are also scrubbed from error and warning text,
    together with PAN-shaped text in message fields.
    """
    if not isinstance(payload, dict):
        raise TypeError("CAS payload must be a dictionary")

    sensitive_values: list[str] = []

    def collect(value: Any, parent_key: str | None = None) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if str(key).casefold() in _SENSITIVE_KEYS and isinstance(child, str):
                    if child.strip():
                        sensitive_values.append(child.strip())
                collect(child, str(key).casefold())
        elif isinstance(value, (list, tuple)):
            for child in value:
                collect(child, parent_key)
        elif isinstance(value, str) and parent_key in _MESSAGE_KEYS:
            # Investor names may only be recognizable inside labeled message
            # text ("Investor Avery Example PAN ..."). Capture the name there
            # and scrub that exact string from every message field, so an
            # unlabeled repeat of the same name cannot leak.
            for match in _INVESTOR_LABELED_TEXT_PATTERN.finditer(value):
                name = match.group("name").strip()
                if name:
                    sensitive_values.append(name)

    collect(payload)
    sensitive_values = sorted(set(sensitive_values), key=len, reverse=True)

    def redact_text(value: str) -> str:
        redacted = _PAN_TEXT_PATTERN.sub("[REDACTED]", value)
        redacted = _INVESTOR_LABELED_TEXT_PATTERN.sub("Investor [REDACTED]", redacted)
        redacted = _FOLIO_LABELED_TEXT_PATTERN.sub(r"\1[REDACTED]", redacted)
        redacted = _FOLIO_CODE_TEXT_PATTERN.sub("[REDACTED]", redacted)
        for sensitive in sensitive_values:
            pattern = r"(?<![A-Za-z0-9])" + re.escape(sensitive) + r"(?![A-Za-z0-9])"
            redacted = re.sub(pattern, "[REDACTED]", redacted, flags=re.IGNORECASE)
        return redacted

    def copy_and_redact(value: Any, parent_key: str | None = None) -> Any:
        if isinstance(value, dict):
            output = {}
            for key, child in value.items():
                normalized_key = str(key).casefold()
                if normalized_key in _SENSITIVE_KEYS:
                    output[key] = None
                else:
                    output[key] = copy_and_redact(child, normalized_key)
            return output
        if isinstance(value, (list, tuple)):
            return [copy_and_redact(child, parent_key) for child in value]
        if isinstance(value, str) and parent_key in _MESSAGE_KEYS:
            if parent_key == "filename":
                value = redact_filename(value)
            return redact_text(value)
        return value

    return copy_and_redact(payload)


def redact_result_for_response(result: Any) -> Any:
    """Return a privacy-safe copy of one processing result, or the input.

    Non-dictionary values (``None`` for failed reports, for example) pass
    through untouched so existing response shapes stay intact.
    """
    if isinstance(result, dict):
        return redact_sensitive_cas_payload(result)
    return result

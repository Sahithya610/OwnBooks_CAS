"""Normalization helpers for CAS investor and fund identity fields."""

import re
from collections.abc import Mapping
from typing import Any


_WHITESPACE_PATTERN = re.compile(r"\s+")


def normalize_text(value: Any) -> str | None:
    """Trim text and collapse whitespace while preserving case and punctuation."""
    if value is None:
        return None
    normalized = _WHITESPACE_PATTERN.sub(" ", str(value).strip())
    return normalized or None


def _normalize_name(value: Any) -> str | None:
    normalized = normalize_text(value)
    return normalized.casefold() if normalized is not None else None


def _normalize_identifier(value: Any) -> str | None:
    """Normalize identifier case and whitespace without removing punctuation."""
    normalized = normalize_text(value)
    if normalized is None:
        return None
    return normalized.replace(" ", "").upper() or None


def normalize_scheme_name(scheme_name: Any) -> str | None:
    """Return a case-folded, whitespace-normalized scheme name.

    Punctuation and words such as ``Direct``, ``Regular``, ``Growth`` and
    ``IDCW`` are retained because they can distinguish share classes.
    """
    return _normalize_name(scheme_name)


def normalize_amc_name(amc_name: Any) -> str | None:
    """Return a case-folded AMC name with repeated whitespace collapsed."""
    return _normalize_name(amc_name)


def normalize_isin(isin: Any) -> str | None:
    """Normalize an ISIN's case and insignificant whitespace, retaining symbols."""
    return _normalize_identifier(isin)


def normalize_scheme_code(scheme_code: Any) -> str | None:
    """Normalize a scheme code's case and whitespace, retaining punctuation."""
    return _normalize_identifier(scheme_code)


def normalize_pan(pan: Any) -> str | None:
    """Normalize PAN casing and whitespace without changing its characters."""
    return _normalize_identifier(pan)


def normalize_folio(folio: Any) -> str | None:
    """Trim and collapse folio whitespace while preserving case and punctuation."""
    return normalize_text(folio)


def normalize_cas_data(cas_data: Mapping[str, Any]) -> dict[str, Any]:
    """Return a shallow copy enriched with normalized identity fields.

    Original investor and scheme values are preserved. Each scheme mapping is
    copied, while transaction objects and other nested values are left intact.
    """
    if not isinstance(cas_data, Mapping):
        raise TypeError("cas_data must be a mapping")

    schemes = cas_data.get("schemes", [])
    if schemes is None:
        schemes = []
    if not isinstance(schemes, list):
        raise ValueError("cas_data['schemes'] must be a list")

    normalized_data = dict(cas_data)
    normalized_data["normalized_investor_name"] = normalize_text(
        cas_data.get("investor_name")
    )
    normalized_data["normalized_pan"] = normalize_pan(cas_data.get("pan"))

    normalized_schemes = []
    for index, scheme in enumerate(schemes, start=1):
        if not isinstance(scheme, Mapping):
            raise ValueError(f"CAS scheme {index} must be a mapping")
        normalized_scheme = dict(scheme)
        normalized_scheme["normalized_amc"] = normalize_amc_name(scheme.get("amc"))
        normalized_scheme["normalized_scheme_name"] = normalize_scheme_name(
            scheme.get("scheme_name")
        )
        normalized_scheme["normalized_isin"] = normalize_isin(scheme.get("isin"))
        normalized_scheme["normalized_scheme_code"] = normalize_scheme_code(
            scheme.get("scheme_code")
        )
        normalized_scheme["normalized_folio"] = normalize_folio(scheme.get("folio"))
        normalized_schemes.append(normalized_scheme)

    normalized_data["schemes"] = normalized_schemes
    return normalized_data

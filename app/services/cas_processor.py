"""Coordinate the PDF-to-analysis CAS processing workflow."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Callable, Any

from app.comparison.comparator import (
    ComparisonPolicy,
    ComparisonStatus,
    NAVComparisonResult,
    compare_fund_nav,
)
from app.arbitrage.reference_errors import ReferenceNAVConflictError
from app.extraction.cas_parser import (
    parse_cas_text,
    statement_completeness_evidence,
)
from app.extraction.cas_validator import validate_cas
from app.extraction.pdf_reader import extract_text_from_pdf
from app.services.fund_matcher import (
    InvalidCASDataError,
    ReferenceDataError,
    match_funds,
)
from app.services.switch_analyzer import identify_switch_candidates
from app.services.transaction_analyzer import analyze_transactions
from app.normalization.normalize import normalize_cas_data, normalize_isin


class EmptyPDFTextError(ValueError):
    """Raised when a readable PDF contains no extractable text."""


class FundMatchingExecutionError(Exception):
    """Raised when matching fails for an unexpected internal reason."""


def _statement_date(value: Any) -> date | None:
    """Parse the CAS statement end date without accepting datetimes."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    for pattern in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    return None


def _observation_value(observation: Any, field: str) -> Any:
    if isinstance(observation, dict):
        return observation.get(field)
    return getattr(observation, field, None)


def _observation_date(value: Any) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _sync_reference_fund_observation(
    reference_fund: dict[str, Any],
    observation: Any,
    reference_source: str | None,
) -> None:
    """Keep output reference metadata aligned with the compared observation."""
    if observation is None:
        reference_fund.update({"nav": None, "nav_date": None, "source": None})
        return

    selected_nav = _decimal_or_none(_observation_value(observation, "nav"))
    selected_date = _observation_date(_observation_value(observation, "nav_date"))
    selected_source = _observation_value(observation, "source")
    if not isinstance(selected_source, str) or not selected_source.strip():
        selected_source = reference_source
    reference_fund.update({
        "nav": selected_nav,
        "nav_date": selected_date.isoformat() if selected_date else None,
        "source": selected_source,
    })


def _decimal_or_none(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed.is_finite() else None


def _comparison_payload(result: NAVComparisonResult) -> dict[str, Any]:
    """Return a persistence-safe mapping for the structured comparison."""
    def decimal_text(value: Decimal | None) -> str | None:
        return str(value) if value is not None else None

    return {
        "status": result.status.value,
        "cas_nav": decimal_text(result.cas_nav),
        "reference_nav": decimal_text(result.reference_nav),
        "cas_date": result.cas_date.isoformat() if result.cas_date else None,
        "reference_date": (
            result.reference_date.isoformat() if result.reference_date else None
        ),
        "reference_age_business_days": result.reference_age_business_days,
        "freshness": result.freshness.value if result.freshness else None,
        "absolute_difference": decimal_text(result.absolute_difference),
        "percentage_difference": decimal_text(result.percentage_difference),
        "tolerance": decimal_text(result.tolerance),
        "reason": result.reason,
    }


def _compare_matched_scheme(
    matched_row: dict[str, Any],
    cas_date: date | None,
    *,
    reference_nav_lookup: Callable[[str, date, str | None], Any] | None,
    reference_source: str | None,
    comparison_policy: ComparisonPolicy | None,
) -> None:
    """Attach legacy and structured NAV comparisons to one matched row."""
    cas_scheme = matched_row.get("cas_scheme")
    reference_fund = matched_row.get("reference_fund")
    if not isinstance(cas_scheme, dict) or not isinstance(reference_fund, dict):
        return

    cas_nav = cas_scheme.get("nav")
    reference_isin = reference_fund.get("isin")
    observation = reference_fund
    if cas_date is not None and reference_nav_lookup is not None:
        normalized_isin = normalize_isin(reference_isin)
        if normalized_isin:
            try:
                observation = reference_nav_lookup(
                    normalized_isin, cas_date, reference_source
                )
            except ReferenceNAVConflictError:
                _sync_reference_fund_observation(
                    reference_fund, None, reference_source
                )
                result = compare_fund_nav(
                    cas_nav, None, cas_date, None, comparison_policy,
                    source_conflict=True,
                )
                matched_row["nav_comparison"] = {
                    "cas_nav": _decimal_or_none(cas_nav),
                    "reference_nav": None,
                    "difference": None,
                }
                matched_row["nav_comparison_result"] = _comparison_payload(result)
                return
            except ReferenceDataError:
                raise
            except Exception as exc:
                raise ReferenceDataError("Reference NAV lookup failed") from exc

            # None means no eligible NAV. Reject malformed or unrelated
            # observations before copying their values into the response.
            if observation is not None:
                if not isinstance(observation, dict) or not {"nav", "nav_date"} <= observation.keys():
                    raise ReferenceDataError("Invalid reference NAV observation")
                if "isin" in observation and normalize_isin(observation["isin"]) != normalized_isin:
                    raise ReferenceDataError("Reference NAV belongs to a different ISIN")
                if reference_source and observation.get("source", reference_source) != reference_source:
                    raise ReferenceDataError("Reference NAV belongs to a different source")
            _sync_reference_fund_observation(
                reference_fund, observation, reference_source
            )

    if cas_date is None:
        result = NAVComparisonResult(
            status=ComparisonStatus.INVALID_DATA,
            cas_nav=None,
            reference_nav=None,
            cas_date=None,
            reference_date=None,
            reason="CAS statement end date is missing or invalid",
        )
        selected_nav = None
    else:
        selected_nav = _observation_value(observation, "nav")
        selected_date = _observation_date(_observation_value(observation, "nav_date"))
        result = compare_fund_nav(
            cas_nav,
            selected_nav,
            cas_date,
            selected_date,
            comparison_policy,
        )

    cas_decimal = _decimal_or_none(cas_nav)
    reference_decimal = _decimal_or_none(selected_nav) if cas_date is not None else None
    legacy_difference = (
        cas_decimal - reference_decimal
        if cas_decimal is not None and reference_decimal is not None
        else None
    )
    matched_row["nav_comparison"] = {
        "cas_nav": cas_decimal,
        "reference_nav": reference_decimal,
        "difference": legacy_difference,
    }
    matched_row["nav_comparison_result"] = _comparison_payload(result)


def process_cas_pdf(
    pdf_path,
    filename,
    password=None,
    reference_data=None,
    reference_index=None,
    *,
    reference_nav_lookup: Callable[[str, date, str | None], Any] | None = None,
    reference_source: str | None = None,
    comparison_policy: ComparisonPolicy | None = None,
):
    """Extract and analyze a CAS PDF, returning the upload response payload.

    This function has no FastAPI or SQLAlchemy dependency. Callers own the PDF
    path lifecycle and may provide matching reference records directly;
    ``None`` preserves the matcher's configured sample-CSV fallback. An
    optional NAV lookup can provide historical, source-selected observations.
    """
    text = extract_text_from_pdf(pdf_path, password=password)
    if not text.strip():
        raise EmptyPDFTextError("Could not extract text from PDF")

    cas_data = normalize_cas_data(parse_cas_text(text))
    errors = validate_cas(cas_data)
    completeness_evidence = statement_completeness_evidence(text, cas_data)
    is_complete = False if errors else completeness_evidence

    if errors:
        matching_result = None
        transaction_analysis = None
        switch_analysis = None
    else:
        try:
            if reference_index is not None:
                matching_result = match_funds(cas_data, reference_index=reference_index)
            elif reference_data is None:
                matching_result = match_funds(cas_data)
            else:
                matching_result = match_funds(cas_data, reference_data=reference_data)
        except (ReferenceDataError, InvalidCASDataError):
            raise
        except Exception as exc:
            raise FundMatchingExecutionError from exc

        transaction_analysis = analyze_transactions(cas_data)
        switch_analysis = identify_switch_candidates(cas_data, matching_result)
        cas_date = _statement_date(
            (cas_data.get("statement_period") or {}).get("end")
            if isinstance(cas_data.get("statement_period"), dict)
            else None
        )
        for matched_row in matching_result.get("matched", []):
            if isinstance(matched_row, dict):
                _compare_matched_scheme(
                    matched_row,
                    cas_date,
                    reference_nav_lookup=reference_nav_lookup,
                    reference_source=reference_source,
                    comparison_policy=comparison_policy,
                )

    return {
        "filename": filename,
        "cas_data": cas_data,
        "errors": errors,
        "is_valid": len(errors) == 0,
        "is_complete": is_complete,
        "matching_result": matching_result,
        "transaction_analysis": transaction_analysis,
        "switch_analysis": switch_analysis,
    }

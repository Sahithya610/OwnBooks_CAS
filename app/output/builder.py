"""Build the versioned public response from Member 1's processing payload."""

import math
from typing import Any

from app.output.schemas import (
    ArbitrageSchema,
    CASDetailsSchema,
    CASResponseSchema,
    ComparisonFieldSchema,
    ComparisonSchema,
    ErrorSchema,
    HistoricalComparisonSchema,
    MatchSchema,
    SchemeSchema,
    SchemeTransactionAnalysisSchema,
    SwitchAnalysisSchema,
    TransactionAnalysisSchema,
    TransactionSchema,
)


def _number(value: Any, field: str, *, preserve_invalid: bool = False) -> float | str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        if preserve_invalid:
            return str(value)
        raise ValueError(f"{field} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        if preserve_invalid:
            return str(value)
        raise ValueError(f"{field} must be a finite number") from exc
    if not math.isfinite(number):
        if preserve_invalid:
            return str(value)
        raise ValueError(f"{field} must be a finite number")
    return number


def _error_items(values, *, stage: str) -> list[ErrorSchema]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError(f"{stage} entries must be a list")

    result = []
    for value in values:
        if isinstance(value, str):
            result.append(ErrorSchema(stage=stage, message=value))
        elif isinstance(value, dict):
            result.append(ErrorSchema(
                stage=str(value.get("stage") or stage),
                message=value.get("message", ""),
                code=value.get("code"),
            ))
        else:
            raise ValueError(f"Each {stage} entry must be a string or object")
    return result


def _same_scheme(candidate, scheme) -> bool:
    if candidate is scheme:
        return True
    if not isinstance(candidate, dict):
        return False
    if candidate == scheme:
        return True
    identity_fields = tuple(
        field for field in ("folio", "isin", "scheme_code", "scheme_name")
        if field in candidate and field in scheme
        and (candidate.get(field) is not None or scheme.get(field) is not None)
    )
    return bool(identity_fields) and all(
        candidate.get(field) == scheme.get(field) for field in identity_fields
    )


def _take_scheme_row(rows: list[dict], scheme: dict) -> dict | None:
    for index, row in enumerate(rows):
        if isinstance(row, dict) and _same_scheme(row.get("cas_scheme", row), scheme):
            return rows.pop(index)
    return None


def _transaction(value: dict, *, is_valid: bool) -> TransactionSchema:
    if not isinstance(value, dict):
        raise ValueError("Each CAS transaction must be an object")
    return TransactionSchema(
        date=value.get("date"),
        type=value.get("type"),
        amount=_number(value.get("amount"), "transaction.amount", preserve_invalid=not is_valid),
        units=_number(value.get("units"), "transaction.units", preserve_invalid=not is_valid),
        nav=_number(value.get("nav"), "transaction.nav", preserve_invalid=not is_valid),
    )


def _cas_details(scheme: dict, statement_period, *, is_valid: bool) -> CASDetailsSchema:
    transactions = scheme.get("transactions")
    if transactions is None:
        transactions = []
    if not isinstance(transactions, list):
        raise ValueError("CAS scheme transactions must be a list")

    as_of = statement_period.get("end") if isinstance(statement_period, dict) else None
    return CASDetailsSchema(
        opening_units=_number(scheme.get("opening_units"), "opening_units", preserve_invalid=not is_valid),
        closing_units=_number(scheme.get("closing_units"), "closing_units", preserve_invalid=not is_valid),
        closing_nav=_number(scheme.get("nav"), "nav", preserve_invalid=not is_valid),
        valuation=_number(scheme.get("valuation"), "valuation", preserve_invalid=not is_valid),
        as_of=as_of,
        transactions=[_transaction(item, is_valid=is_valid) for item in transactions],
    )


def _analysis_model(summary: dict | None) -> SchemeTransactionAnalysisSchema | None:
    if summary is None:
        return None
    fields = {
        "total_purchase_amount", "total_sip_amount", "total_redemption_amount",
        "total_switch_in_amount", "total_switch_out_amount", "net_invested_amount",
        "net_units", "current_value", "closing_units", "units_difference",
    }
    converted = {key: _number(summary.get(key), key) for key in fields}
    return SchemeTransactionAnalysisSchema(
        isin=summary.get("isin"),
        # Keep the response field for compatibility but never echo raw folios.
        folio=None,
        scheme_name=summary.get("scheme_name"),
        units_match=summary.get("units_match"),
        **converted,
    )


def _map_scheme(scheme, matched_rows, unmatched_rows, analysis_summaries, statement_period, is_valid):
    matched = _take_scheme_row(matched_rows, scheme)
    unmatched = None if matched is not None else _take_scheme_row(unmatched_rows, scheme)

    if not is_valid:
        match = MatchSchema(
            method="NONE", status="INVALID", reason="cas_validation_failed"
        )
        status = "INVALID"
        reference_fund = None
        nav_comparison = None
    elif matched is not None:
        method = matched.get("match_method", "NONE")
        if method == "SCHEME_CODE":
            method = "SCHEME_CODE"
        match = MatchSchema(
            method=method,
            confidence=_number(matched.get("match_confidence"), "match_confidence"),
            assumption=matched.get("match_assumption"),
            status="MATCHED",
        )
        status = "MATCHED"
        reference_fund = matched.get("reference_fund")
        nav_comparison = matched.get("nav_comparison")
    else:
        reason = unmatched.get("match_reason") if unmatched else "no_match_result"
        ambiguous = isinstance(reason, str) and reason.startswith("ambiguous_")
        match = MatchSchema(
            method="NONE",
            status="AMBIGUOUS" if ambiguous else "UNMATCHED",
            reason=reason,
        )
        status = "UNMATCHED"
        reference_fund = None
        nav_comparison = None

    if not isinstance(reference_fund, dict):
        reference_fund = {}
    arbitrage = ArbitrageSchema(
        matched_fund=reference_fund.get("scheme_name"),
        isin=reference_fund.get("isin"),
        nav=_number(reference_fund.get("nav"), "reference.nav"),
        nav_date=reference_fund.get("nav_date"),
        source=reference_fund.get("source"),
    )

    comparison_values = {"fields": []}
    if isinstance(nav_comparison, dict):
        comparison_values["fields"] = [
            ComparisonFieldSchema(
                field="nav",
                cas=_number(nav_comparison.get("cas_nav"), "comparison.cas_nav"),
                arbitrage=_number(
                    nav_comparison.get("reference_nav"), "comparison.reference_nav"
                ),
                difference=_number(
                    nav_comparison.get("difference"), "comparison.difference"
                ),
                equal=None,
            )
        ]
    nav_result = matched.get("nav_comparison_result") if matched is not None else None
    if isinstance(nav_result, dict):
        comparison_values.update({
            "status": nav_result.get("status"),
            "freshness": nav_result.get("freshness"),
            "cas_date": nav_result.get("cas_date"),
            "reference_date": nav_result.get("reference_date"),
            "reference_age_business_days": nav_result.get(
                "reference_age_business_days"
            ),
            "absolute_difference": _number(
                nav_result.get("absolute_difference"),
                "comparison.absolute_difference",
            ),
            "percentage_difference": _number(
                nav_result.get("percentage_difference"),
                "comparison.percentage_difference",
            ),
            "tolerance": _number(
                nav_result.get("tolerance"), "comparison.tolerance"
            ),
            "reason": nav_result.get("reason"),
        })
    comparison = ComparisonSchema(**comparison_values)

    return SchemeSchema(
        amc_name=scheme.get("amc"),
        scheme_name=scheme.get("scheme_name"),
        scheme_code=scheme.get("scheme_code"),
        isin=scheme.get("isin"),
        cas=_cas_details(scheme, statement_period, is_valid=is_valid),
        arbitrage=arbitrage,
        match=match,
        comparison=comparison,
        transaction_analysis=_analysis_model(_take_scheme_row(analysis_summaries, scheme)),
        status=status,
    )


def build_cas_response(
    processing_result: dict,
    *,
    processing_id: str | None = None,
    report_id: str | None = None,
    processing_date: str | None = None,
    investor_ref: str | None = None,
) -> CASResponseSchema:
    """Convert Member 1's ``process_cas_pdf`` payload to a validated response.

    Optional IDs, date, and opaque investor reference are copied only when a
    caller supplies them (or the processor payload already contains them).
    Parser-backed ``is_complete`` is copied the same way; ``None`` means
    completeness is unknown. This builder never creates identifiers and never
    returns investor name or PAN from the raw CAS payload. Call ``model_dump(mode="json")`` for a
    JSON-compatible dictionary suitable for the persistence result column.
    """
    if not isinstance(processing_result, dict):
        raise TypeError("processing_result must be a dictionary")
    historical_payload = processing_result.get("historical_changes")
    if historical_payload is not None and not isinstance(historical_payload, dict):
        raise ValueError("historical_changes must be an object or null")
    historical_changes = (
        HistoricalComparisonSchema.model_validate(historical_payload)
        if historical_payload is not None
        else None
    )
    cas_data = processing_result.get("cas_data")
    if not isinstance(cas_data, dict):
        raise ValueError("processing_result must contain cas_data as an object")
    schemes = cas_data.get("schemes", [])
    if not isinstance(schemes, list):
        raise ValueError("cas_data.schemes must be a list")

    matching_result = processing_result.get("matching_result") or {}
    if not isinstance(matching_result, dict):
        raise ValueError("matching_result must be an object or null")
    matched_rows = matching_result.get("matched", [])
    unmatched_rows = matching_result.get("unmatched", [])
    if not isinstance(matched_rows, list) or not isinstance(unmatched_rows, list):
        raise ValueError("matching_result matched and unmatched values must be lists")
    matched_rows = list(matched_rows)
    unmatched_rows = list(unmatched_rows)

    is_valid = processing_result.get("is_valid")
    if not isinstance(is_valid, bool):
        raise ValueError("processing_result.is_valid must be a boolean")
    completeness = processing_result.get("is_complete")
    if completeness is not None and not isinstance(completeness, bool):
        raise ValueError("processing_result.is_complete must be a boolean or null")
    transaction_analysis = processing_result.get("transaction_analysis")
    if transaction_analysis is not None and not isinstance(transaction_analysis, dict):
        raise ValueError("transaction_analysis must be an object or null")
    transaction_analysis = transaction_analysis or {}
    summaries = transaction_analysis.get("scheme_summaries", [])
    if not isinstance(summaries, list):
        raise ValueError("transaction_analysis.scheme_summaries must be a list")

    switch_analysis = processing_result.get("switch_analysis")
    if switch_analysis is not None and not isinstance(switch_analysis, dict):
        raise ValueError("switch_analysis must be an object or null")
    if switch_analysis is not None:
        candidates = switch_analysis.get("candidates", [])
        if not isinstance(candidates, list):
            raise ValueError("switch_analysis.candidates must be a list")
        switch_model = SwitchAnalysisSchema(
            candidates=[{
                **candidate,
                "valuation": _number(candidate.get("valuation"), "candidate.valuation"),
                "closing_units": _number(
                    candidate.get("closing_units"), "candidate.closing_units"
                ),
            } for candidate in candidates if isinstance(candidate, dict)],
            total_potential_value=_number(
                switch_analysis.get("total_potential_value"), "total_potential_value"
            ),
        )
        if len(switch_model.candidates) != len(candidates):
            raise ValueError("Each switch candidate must be an object")
    else:
        switch_model = None

    errors = _error_items(processing_result.get("errors", []), stage="validation")
    # Redacted folios can share an ISIN. Consume each summary once in input order.
    remaining_summaries = list(summaries)
    mapped_schemes = [
        _map_scheme(
            scheme,
            matched_rows,
            unmatched_rows,
            remaining_summaries,
            cas_data.get("statement_period"),
            is_valid,
        )
        for scheme in schemes
        if isinstance(scheme, dict)
    ]
    if len(mapped_schemes) != len(schemes):
        raise ValueError("Each CAS scheme must be an object")

    warnings = _error_items(processing_result.get("warnings", []), stage="processing")
    for index, scheme in enumerate(mapped_schemes):
        comparison = scheme.comparison
        code = comparison.status
        if code in {None, "MATCHED", "DIFFERENCE_FOUND"}:
            code = "STALE_WARNING" if comparison.freshness == "STALE_WARNING" else None
        if code:
            warnings.append(ErrorSchema(
                stage="nav_comparison", code=code,
                message=f"Check schemes[{index}].comparison for NAV reference details.",
            ))

    result = CASResponseSchema.model_validate({
        "processing_id": processing_id or processing_result.get("processing_id"),
        "report_id": report_id or processing_result.get("report_id"),
        "processing_date": processing_date or processing_result.get("processing_date"),
        "investor_ref": investor_ref or processing_result.get("investor_ref"),
        "filename": processing_result.get("filename"),
        "status": processing_result.get("status", "COMPLETED"),
        "validation_status": "VALID" if is_valid else "INVALID",
        "is_valid": is_valid,
        "is_complete": completeness,
        "schemes": mapped_schemes,
        "transaction_analysis": TransactionAnalysisSchema(
            scheme_summaries=[
                _analysis_model(summary)
                for summary in summaries
            ],
            total_invested_amount=_number(
                transaction_analysis.get("total_invested_amount"),
                "total_invested_amount",
            ),
            total_current_value=_number(
                transaction_analysis.get("total_current_value"),
                "total_current_value",
            ),
        ) if processing_result.get("transaction_analysis") is not None else None,
        "switch_analysis": switch_model,
        "historical_changes": historical_changes,
        "errors": errors,
        "warnings": warnings,
    })
    return result

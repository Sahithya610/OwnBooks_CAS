"""Identify a CAS scheme against normalized mutual-fund reference records."""

import re
from rapidfuzz.fuzz import token_sort_ratio

from app.normalization.normalize import (
    normalize_amc_name,
    normalize_isin,
    normalize_scheme_code,
    normalize_scheme_name,
)
from app.output.schemas import MatchSchema


FUZZY_NAME_THRESHOLD = 90.0
FUZZY_AMBIGUITY_MARGIN = 5.0
_PLAN_MARKERS = (
    "direct", "regular", "growth", "idcw", "dividend",
    "reinvestment", "payout", "bonus",
)


def _normalize_namespace(value):
    if not isinstance(value, str):
        return None
    return " ".join(value.casefold().split()) or None


def _plan_signature(record):
    explicit_plan = record.get("plan")
    source = (
        explicit_plan
        if isinstance(explicit_plan, str) and explicit_plan.strip()
        else record.get("scheme_name")
    )
    if not isinstance(source, str):
        return None

    normalized = normalize_scheme_name(source)
    if normalized is None:
        return None
    markers = tuple(
        marker for marker in _PLAN_MARKERS
        if re.search(rf"\b{re.escape(marker)}\b", normalized, re.IGNORECASE)
    )
    return markers or (normalized if explicit_plan else None)


def metadata_conflicts(cas_scheme, reference_fund):
    """Return whether known AMC or plan values contradict a candidate fund."""
    cas_amc = normalize_amc_name(cas_scheme.get("amc"))
    reference_amc = normalize_amc_name(reference_fund.get("amc"))
    if cas_amc and reference_amc and cas_amc != reference_amc:
        return True

    cas_plan = _plan_signature(cas_scheme)
    reference_plan = _plan_signature(reference_fund)
    return cas_plan is not None and reference_plan is not None and cas_plan != reference_plan


def _identification_result(fund, method, confidence, assumption, reason=None):
    return {
        "fund": fund,
        "match": MatchSchema(
            method=method,
            confidence=float(confidence),
            assumption=assumption,
        ),
        "reason": reason,
    }


def _unmatched(reason, confidence=0.0):
    return _identification_result(None, "NONE", confidence, False, reason)


def _validate_inputs(scheme, reference_funds):
    if not isinstance(scheme, dict):
        raise TypeError("scheme must be a dictionary")
    if not isinstance(reference_funds, (list, tuple)):
        raise TypeError("reference_funds must be a list or tuple of dictionaries")
    for index, fund in enumerate(reference_funds, start=1):
        if not isinstance(fund, dict):
            raise TypeError(f"reference fund {index} must be a dictionary")


def _identify_by_name(scheme, reference_funds, fuzzy_threshold, ambiguity_margin):
    scheme_name = normalize_scheme_name(scheme.get("scheme_name"))
    if scheme_name is None:
        return _unmatched("missing_identifiers")

    scored_funds = []
    had_named_candidate = False
    for fund in reference_funds:
        reference_name = normalize_scheme_name(fund.get("scheme_name"))
        if reference_name is None:
            continue
        had_named_candidate = True
        if metadata_conflicts(scheme, fund):
            continue
        score = float(token_sort_ratio(scheme_name, reference_name))
        scored_funds.append((score, fund))

    if not scored_funds:
        reason = "scheme_name_metadata_conflict" if had_named_candidate else "reference_names_missing"
        return _unmatched(reason)

    scored_funds.sort(key=lambda item: item[0], reverse=True)
    best_score, best_fund = scored_funds[0]
    runner_up_score = scored_funds[1][0] if len(scored_funds) > 1 else None

    if best_score < fuzzy_threshold:
        return _unmatched("scheme_name_below_threshold", best_score)
    if runner_up_score is not None and best_score - runner_up_score < ambiguity_margin:
        return _unmatched("ambiguous_scheme_name", best_score)
    return _identification_result(best_fund, "FUZZY_NAME", best_score, True)


def identify_fund(
    scheme,
    reference_funds,
    *,
    fuzzy_threshold=FUZZY_NAME_THRESHOLD,
    ambiguity_margin=FUZZY_AMBIGUITY_MARGIN,
):
    """Identify one scheme by ISIN, safe scheme code, then cautious name match.

    A present ISIN is authoritative and is never overridden. Code fallback
    requires equal, nonempty namespaces and rejects AMC/plan conflicts. Fuzzy
    matching is considered only when both identifiers are absent. Exact
    matches return confidence 100; ambiguous or weak candidates return method
    ``NONE`` and an explicit reason.
    """
    _validate_inputs(scheme, reference_funds)
    if isinstance(fuzzy_threshold, bool) or not isinstance(fuzzy_threshold, (int, float)):
        raise TypeError("fuzzy_threshold must be numeric")
    if isinstance(ambiguity_margin, bool) or not isinstance(ambiguity_margin, (int, float)):
        raise TypeError("ambiguity_margin must be numeric")
    if not 0 <= fuzzy_threshold <= 100 or not 0 <= ambiguity_margin <= 100:
        raise ValueError("fuzzy thresholds must be between 0 and 100")

    isin = normalize_isin(scheme.get("isin"))
    if isin:
        matches = [fund for fund in reference_funds if normalize_isin(fund.get("isin")) == isin]
        if len(matches) == 1:
            return _identification_result(matches[0], "ISIN", 100.0, False)
        if len(matches) > 1:
            return _unmatched("ambiguous_isin")
        return _unmatched("isin_not_found")

    scheme_code = normalize_scheme_code(scheme.get("scheme_code"))
    if scheme_code:
        namespace = _normalize_namespace(scheme.get("scheme_code_namespace"))
        if namespace is None:
            return _unmatched("scheme_code_namespace_missing")
        matches = [
            fund for fund in reference_funds
            if normalize_scheme_code(fund.get("scheme_code")) == scheme_code
            and _normalize_namespace(fund.get("scheme_code_namespace")) == namespace
        ]
        if len(matches) > 1:
            return _unmatched("ambiguous_scheme_code")
        if not matches:
            return _unmatched("scheme_code_not_found")
        if metadata_conflicts(scheme, matches[0]):
            return _unmatched("scheme_code_metadata_conflict")
        return _identification_result(matches[0], "CODE", 100.0, False)

    return _identify_by_name(
        scheme, reference_funds, float(fuzzy_threshold), float(ambiguity_margin)
    )

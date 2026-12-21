"""Apply fund identification to collections of CAS schemes."""

from app.identification.fund_identifier import identify_fund


def match_schemes(cas_schemes, reference_funds):
    """Identify each CAS scheme and retain its method, confidence, and reason.

    Args:
        cas_schemes: Iterable of CAS scheme dictionaries.
        reference_funds: Iterable of validated reference dictionaries.

    Returns a dictionary containing matched records, original unmatched scheme
    dictionaries, per-scheme identification details, and aggregate counts.
    This layer does not calculate NAV comparisons.
    """
    if not isinstance(cas_schemes, (list, tuple)):
        raise TypeError("cas_schemes must be a list or tuple")
    if not isinstance(reference_funds, (list, tuple)):
        raise TypeError("reference_funds must be a list or tuple")

    reference_funds = list(reference_funds)
    matched = []
    unmatched = []
    match_results = []

    for scheme in cas_schemes:
        result = identify_fund(scheme, reference_funds)
        match_record = {
            "cas_scheme": scheme,
            "reference_fund": result["fund"],
            "match": result["match"].model_dump(),
            "reason": result["reason"],
        }
        match_results.append(match_record)
        if result["fund"] is None:
            unmatched.append(scheme)
        else:
            matched.append(match_record)

    return {
        "matched": matched,
        "unmatched": unmatched,
        "match_results": match_results,
        "total_schemes": len(cas_schemes),
        "matched_count": len(matched),
        "unmatched_count": len(unmatched),
    }

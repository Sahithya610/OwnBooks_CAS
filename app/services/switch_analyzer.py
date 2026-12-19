def identify_switch_candidates(cas_data, matching_result):
    unmatched_schemes = matching_result["unmatched"]

    candidates = []
    value = 0

    for scheme in unmatched_schemes:
        value += scheme.get("valuation") or 0
        candidates.append({
            "scheme_name": scheme.get("scheme_name"),
            "isin": scheme.get("isin"),
            "amc": scheme.get("amc"),
            "valuation": scheme.get("valuation"),
            "closing_units": scheme.get("closing_units")
        })

    return {
        "candidates": candidates,
        "total_potential_value": value
    }
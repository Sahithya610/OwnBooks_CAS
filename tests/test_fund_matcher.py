import copy
from collections import Counter
from decimal import Decimal

import pytest

from app.services.fund_matcher import (
    build_reference_index,
    load_reference_data,
    match_funds,
)


def _cas_scheme(isin="TEST001", folio="FOL1", nav=12.5):
    return {
        "amc": "Example AMC",
        "scheme_name": "Example Fund",
        "scheme_code": "EX001",
        "isin": isin,
        "folio": folio,
        "nav": nav,
        "closing_units": 0.0,
        "valuation": 0.0,
        "transactions": [],
    }


def test_supplied_reference_data_matches_without_mutating_inputs():
    cas_data = {"schemes": [_cas_scheme(isin=" test001 ")]}
    reference_data = [{"isin": " test001 ", "nav": "12.25", "scheme_name": " Reference "}]
    original_cas = copy.deepcopy(cas_data)
    original_reference = copy.deepcopy(reference_data)

    result = match_funds(cas_data, reference_data=reference_data)

    assert result["matched_count"] == 1
    assert result["unmatched_count"] == 0
    assert result["matched"][0]["match_method"] == "ISIN"
    assert result["matched"][0]["match_status"] == "MATCHED"
    assert result["matched"][0]["reference_fund"] == {
        "isin": "TEST001", "nav": Decimal("12.25"), "scheme_name": "Reference"
    }
    assert result["matched"][0]["nav_comparison"] == {
        "cas_nav": Decimal("12.5"), "reference_nav": Decimal("12.25"),
        "difference": Decimal("0.25")
    }
    assert cas_data == original_cas
    assert reference_data == original_reference


def test_csv_fallback_uses_existing_sample_reference_data():
    cas_data = {"schemes": [_cas_scheme(isin="inf000arb001", nav=11.5)]}

    result = match_funds(cas_data)

    assert result["matched_count"] == 1
    assert result["matched"][0]["match_method"] == "ISIN"
    assert result["matched"][0]["match_status"] == "MATCHED"
    assert result["matched"][0]["reference_fund"]["amc"] == "Demo AMC One"
    assert result["matched"][0]["nav_comparison"] == {
        "cas_nav": Decimal("11.5"), "reference_nav": Decimal("11.23"),
        "difference": Decimal("0.27")
    }


def test_load_reference_data_reads_csv_records(tmp_path):
    csv_path = tmp_path / "reference.csv"
    csv_path.write_text(
        " AMC , ISIN , NAV ,scheme_name\n"
        "Example AMC, test001 ,12.25,Example Fund\n",
        encoding="utf-8",
    )

    rows = load_reference_data(csv_path)

    assert rows == [{
        "amc": "Example AMC", "isin": "test001", "nav": "12.25",
        "scheme_name": "Example Fund",
    }]
    assert build_reference_index(rows)["TEST001"]["nav"] == Decimal("12.25")


def test_duplicate_reference_isins_are_rejected_after_normalization():
    with pytest.raises(ValueError, match="Duplicate ISIN found: TEST001"):
        build_reference_index([
            {"isin": "test001", "nav": 10},
            {"isin": " TEST001 ", "nav": 11},
        ])


def test_empty_cas_and_explicitly_empty_reference_data_are_distinct_from_fallback():
    empty_cas_result = match_funds({"schemes": []}, reference_data=[])
    assert empty_cas_result == {
        "matched": [], "unmatched": [], "total_schemes": 0,
        "matched_count": 0, "unmatched_count": 0,
    }

    cas_data = {"schemes": [_cas_scheme(isin="INF000ARB001", nav=11.23)]}
    supplied_empty_result = match_funds(cas_data, reference_data=[])
    fallback_result = match_funds(cas_data, reference_data=None)

    assert supplied_empty_result["matched"] == []
    assert supplied_empty_result["unmatched"] == [{
        **cas_data["schemes"][0],
        "match_status": "UNMATCHED",
        "match_reason": "empty_reference_data",
    }]
    assert supplied_empty_result["unmatched_count"] == 1
    assert fallback_result["matched_count"] == 1


def test_same_isin_in_multiple_folios_keeps_each_cas_holding():
    cas_data = {"schemes": [
        _cas_scheme(isin="TEST001", folio="FOL1", nav=12.5),
        _cas_scheme(isin=" test001 ", folio="FOL2", nav=12.6),
    ]}

    result = match_funds(cas_data, reference_data=[{"isin": "TEST001", "nav": 12.0}])

    assert result["matched_count"] == 2
    assert result["matched_count"] + result["unmatched_count"] == result["total_schemes"]
    assert [row["cas_scheme"]["folio"] for row in result["matched"]] == ["FOL1", "FOL2"]
    assert [row["nav_comparison"]["difference"] for row in result["matched"]] == [
        Decimal("0.5"), Decimal("0.6")
    ]


@pytest.mark.parametrize(
    "scheme,reference_data,reason",
    [
        ({**_cas_scheme(isin="", folio="FOL-MISSING"), "scheme_code": None}, [{"isin": "OTHER", "nav": 1}], "missing_isin"),
        (_cas_scheme(isin="UNKNOWN", folio="FOL-UNKNOWN"), [{"isin": "OTHER", "nav": 1}], "isin_not_found"),
        (_cas_scheme(isin="UNKNOWN", folio="FOL-EMPTY"), [], "empty_reference_data"),
    ],
)
def test_unmatched_classifications_keep_cas_fields_without_claiming_non_arbitrage(
    scheme, reference_data, reason
):
    cas_data = {"schemes": [scheme]}
    original_scheme = copy.deepcopy(scheme)

    result = match_funds(cas_data, reference_data=reference_data)

    assert result["matched"] == []
    assert result["unmatched_count"] == result["total_schemes"] == 1
    unmatched = result["unmatched"][0]
    assert unmatched["match_status"] == "UNMATCHED"
    assert unmatched["match_reason"] == reason
    assert unmatched["folio"] == scheme["folio"]
    assert {key: value for key, value in unmatched.items() if key not in {"match_status", "match_reason"}} == original_scheme
    assert "NON_ARBITRAGE" not in unmatched["match_status"]
    assert scheme == original_scheme


def test_matches_1500_synthetic_reference_records():
    reference_data = [
        {"isin": f"TEST{index:06d}", "nav": 10 + index / 100}
        for index in range(1500)
    ]
    cas_data = {"schemes": [
        _cas_scheme(isin=f"test{index:06d}", folio=f"FOL{index}", nav=10 + index / 100)
        for index in range(1500)
    ]}

    result = match_funds(cas_data, reference_data=reference_data)

    assert result["total_schemes"] == 1500
    assert result["matched_count"] == 1500
    assert result["unmatched_count"] == 0
    assert result["matched_count"] + result["unmatched_count"] == result["total_schemes"]
    assert result["matched"][0]["reference_fund"]["isin"] == "TEST000000"
    assert result["matched"][-1]["reference_fund"]["isin"] == "TEST001499"
    assert all(row["match_method"] == "ISIN" and row["match_status"] == "MATCHED"
               for row in result["matched"])


def test_mixed_holdings_match_exactly_with_1500_reference_records_and_json_safety():
    reference_data = [
        {"isin": f"TEST{index:06d}", "nav": 10 + index / 100}
        for index in range(1500)
    ]
    schemes = [
        _cas_scheme(isin=f"TEST{index:06d}", folio=f"MATCH-{index}", nav=10 + index / 100)
        for index in range(1200)
    ]
    # A repeated ISIN under another folio is a distinct holding and must survive.
    schemes.append(_cas_scheme(isin="TEST000000", folio="MATCH-DUP-FOLIO", nav=10))
    schemes.extend(
        _cas_scheme(isin=f"MISSING{index:04d}", folio=f"UNMATCHED-{index}")
        for index in range(299)
    )
    schemes.append({**_cas_scheme(isin=None, folio="MISSING-ISIN"), "scheme_code": None})
    cas_data = {"schemes": schemes}

    result = match_funds(cas_data, reference_data=reference_data)

    assert result["matched_count"] == 1201
    assert result["unmatched_count"] == 300
    assert result["matched_count"] + result["unmatched_count"] == result["total_schemes"] == len(schemes)
    assert Counter(row["match_reason"] for row in result["unmatched"]) == {
        "isin_not_found": 299,
        "missing_isin": 1,
    }

    source_identities = Counter((scheme["folio"], scheme["isin"]) for scheme in schemes)
    result_schemes = [row["cas_scheme"] for row in result["matched"]] + result["unmatched"]
    result_identities = Counter((scheme["folio"], scheme["isin"]) for scheme in result_schemes)
    assert result_identities == source_identities
    assert len(result_schemes) == len(schemes)
    assert len(result_identities) == len(schemes)

    duplicate_isin_folios = {
        row["cas_scheme"]["folio"]
        for row in result["matched"]
        if row["cas_scheme"]["isin"] == "TEST000000"
    }
    assert duplicate_isin_folios == {"MATCH-0", "MATCH-DUP-FOLIO"}

    repeated_result = match_funds(cas_data, reference_data=reference_data)
    assert result == repeated_result
    assert isinstance(result["matched"][0]["nav_comparison"]["difference"], Decimal)


def test_non_finite_extra_values_are_rejected_before_json_output():
    with pytest.raises(ValueError, match="finite JSON-compatible"):
        match_funds(
            {"schemes": [{**_cas_scheme(), "extra": float("inf")}]},
            reference_data=[{"isin": "TEST001", "nav": 12.5}],
        )

    with pytest.raises(ValueError, match="finite JSON-compatible"):
        match_funds(
            {"schemes": [_cas_scheme()]},
            reference_data=[{"isin": "TEST001", "nav": 12.5, "extra": float("nan")}],
        )


def test_scheme_code_match_requires_shared_namespace_and_preserves_folio():
    cas_scheme = {
        **_cas_scheme(isin=None, folio="FOL-CODE", nav=12.5),
        "scheme_code": " code-42 ",
        "scheme_code_namespace": "Example Catalog v1",
        "amc": "Example AMC",
        "scheme_name": "Example Fund - Direct Growth",
        "plan": "Direct Growth",
    }
    reference_data = [{
        "isin": "REF-CODE-42",
        "scheme_code": "CODE-42",
        "scheme_code_namespace": " example catalog v1 ",
        "amc": "Example AMC",
        "scheme_name": "Example Fund Direct Growth",
        "plan": "Direct Growth",
        "nav": 12.0,
    }]
    cas_before = copy.deepcopy(cas_scheme)
    reference_before = copy.deepcopy(reference_data)

    result = match_funds({"schemes": [cas_scheme]}, reference_data=reference_data)

    assert result["matched_count"] == 1
    matched = result["matched"][0]
    assert matched["match_method"] == "SCHEME_CODE"
    assert matched["match_status"] == "MATCHED"
    assert matched["cas_scheme"]["folio"] == "FOL-CODE"
    assert matched["reference_fund"]["isin"] == "REF-CODE-42"
    assert matched["nav_comparison"]["difference"] == 0.5
    assert cas_scheme == cas_before
    assert reference_data == reference_before


def test_conflicting_present_isin_is_never_overridden_by_matching_scheme_code():
    cas_scheme = {
        **_cas_scheme(isin="CAS-ISIN-DOES-NOT-MATCH"),
        "scheme_code": "CODE-42",
        "scheme_code_namespace": "catalog-v1",
        "amc": "Example AMC",
    }
    reference_data = [{
        "isin": "REFERENCE-ISIN",
        "scheme_code": "CODE-42",
        "scheme_code_namespace": "catalog-v1",
        "amc": "Example AMC",
        "nav": 12.0,
    }]

    result = match_funds({"schemes": [cas_scheme]}, reference_data=reference_data)

    assert result["matched"] == []
    assert result["unmatched_count"] == result["total_schemes"] == 1
    assert result["unmatched"][0]["match_reason"] == "isin_not_found"


def test_duplicate_scheme_codes_are_ambiguous_only_when_fallback_is_needed():
    reference_data = [
        {
            "isin": "REF-1", "scheme_code": "CODE-42",
            "scheme_code_namespace": "catalog-v1", "nav": 10,
        },
        {
            "isin": "REF-2", "scheme_code": "CODE-42",
            "scheme_code_namespace": "catalog-v1", "nav": 11,
        },
    ]
    missing_isin_scheme = {
        **_cas_scheme(isin=None),
        "scheme_code": "CODE-42",
        "scheme_code_namespace": "catalog-v1",
    }

    with pytest.raises(ValueError, match="Ambiguous scheme code"):
        match_funds({"schemes": [missing_isin_scheme]}, reference_data=reference_data)

    # Exact ISIN remains primary and does not require resolving an unused code.
    exact_isin_scheme = _cas_scheme(isin="REF-1")
    result = match_funds({"schemes": [exact_isin_scheme]}, reference_data=reference_data)
    assert result["matched_count"] == 1
    assert result["matched"][0]["match_method"] == "ISIN"


@pytest.mark.parametrize(
    "cas_overrides,reference_overrides",
    [
        ({"amc": "Different AMC"}, {"amc": "Example AMC"}),
        (
            {"scheme_name": "Example Fund - Regular Growth", "plan": "Regular Growth"},
            {"scheme_name": "Example Fund - Direct Growth", "plan": "Direct Growth"},
        ),
    ],
)
def test_scheme_code_match_rejects_amc_or_plan_conflicts(cas_overrides, reference_overrides):
    cas_scheme = {
        **_cas_scheme(isin=None),
        "scheme_code": "CODE-42",
        "scheme_code_namespace": "catalog-v1",
        "amc": "Example AMC",
        "scheme_name": "Example Fund - Direct Growth",
        **cas_overrides,
    }
    reference = {
        "isin": "REF-42",
        "scheme_code": "CODE-42",
        "scheme_code_namespace": "catalog-v1",
        "amc": "Example AMC",
        "scheme_name": "Example Fund - Direct Growth",
        "nav": 12.0,
        **reference_overrides,
    }

    result = match_funds({"schemes": [cas_scheme]}, reference_data=[reference])

    assert result["matched"] == []
    assert result["unmatched"][0]["match_reason"] == "scheme_code_metadata_conflict"


def test_scheme_code_without_namespace_or_identifier_is_not_used_as_a_match():
    reference_data = [{
        "isin": "REF-42",
        "scheme_code": "CODE-42",
        "scheme_code_namespace": "catalog-v1",
        "nav": 12.0,
    }]
    cas_data = {"schemes": [
        {**_cas_scheme(isin=None), "scheme_code": "CODE-42"},
        {**_cas_scheme(isin=None, folio="FOL-NO-IDS"), "scheme_code": None},
    ]}

    result = match_funds(cas_data, reference_data=reference_data)

    assert result["matched"] == []
    assert [row["match_reason"] for row in result["unmatched"]] == [
        "scheme_code_namespace_missing", "missing_isin",
    ]


def test_scheme_code_from_a_different_namespace_does_not_match():
    cas_scheme = {
        **_cas_scheme(isin=None),
        "scheme_code": "CODE-42",
        "scheme_code_namespace": "catalog-v1",
    }
    reference_data = [{
        "isin": "REF-42",
        "scheme_code": "CODE-42",
        "scheme_code_namespace": "catalog-v2",
        "nav": 12.0,
    }]

    result = match_funds({"schemes": [cas_scheme]}, reference_data=reference_data)

    assert result["matched"] == []
    assert result["unmatched"][0]["match_reason"] == "scheme_code_not_found"


def test_fuzzy_name_fallback_only_runs_when_identifiers_are_absent():
    scheme = {
        **_cas_scheme(isin=None),
        "scheme_code": None,
        "scheme_name": "Example Fund Direct Growth",
        "amc": "Example AMC",
        "plan": "Direct Growth",
    }
    reference = [{
        "isin": "REF-FUZZY",
        "scheme_name": "Example Fund - Direct Growth",
        "amc": "Example AMC",
        "plan": "Direct Growth",
        "nav": 12.0,
    }]

    result = match_funds({"schemes": [scheme]}, reference_data=reference)

    assert result["matched_count"] == 1
    matched = result["matched"][0]
    assert matched["match_method"] == "FUZZY_NAME"
    assert matched["match_confidence"] >= 90
    assert matched["match_assumption"] is True


def test_fuzzy_name_fallback_does_not_select_ambiguous_candidates():
    scheme = {
        **_cas_scheme(isin=None),
        "scheme_code": None,
        "scheme_name": "Example Balanced Growth Fund",
    }
    reference = [
        {"isin": "REF-1", "scheme_name": "Example Balanced Growth Fund", "nav": 10},
        {"isin": "REF-2", "scheme_name": "Example Balanced Growth Fund", "nav": 11},
    ]

    result = match_funds({"schemes": [scheme]}, reference_data=reference)

    assert result["matched"] == []
    assert result["unmatched"][0]["match_reason"] == "ambiguous_scheme_name"


def test_fuzzy_name_metadata_conflict_is_not_selected():
    scheme = {
        **_cas_scheme(isin=None),
        "scheme_code": None,
        "scheme_name": "Example Fund Direct Growth",
        "amc": "CAS AMC",
    }
    reference = [{
        "isin": "REF-1",
        "scheme_name": "Example Fund Direct Growth",
        "amc": "Other AMC",
        "nav": 10,
    }]

    result = match_funds({"schemes": [scheme]}, reference_data=reference)

    assert result["matched"] == []
    assert result["unmatched"][0]["match_reason"] == "scheme_name_metadata_conflict"


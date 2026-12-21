from app.identification.fund_identifier import (
    FUZZY_NAME_THRESHOLD,
    identify_fund,
)
from app.matching.matcher import match_schemes
from app.services.fund_matcher import match_funds


FUNDS = [
    {"scheme_name": "Example Growth Fund - Direct", "isin": "INF000EXAMPLE1", "scheme_code": "EXG001", "scheme_code_namespace": "catalog-v1", "amc": "Example AMC", "plan": "Direct Growth"},
    {"scheme_name": "Other Balanced Fund", "isin": "INF000EXAMPLE2", "scheme_code": "OTH002", "scheme_code_namespace": "catalog-v1", "amc": "Other AMC"},
]


def test_exact_isin_match_has_priority_and_normalizes_case_whitespace():
    result = identify_fund(
        {"isin": " inf 000example1 ", "scheme_code": "OTH002", "scheme_code_namespace": "catalog-v1", "scheme_name": "Other Balanced Fund"},
        FUNDS,
    )

    assert result["fund"] is FUNDS[0]
    assert result["match"].method == "ISIN"
    assert result["match"].confidence == 100.0


def test_exact_isin_matches_when_scheme_code_is_missing():
    result = identify_fund(
        {"isin": "INF000EXAMPLE1", "scheme_code": None},
        FUNDS,
    )

    assert result["fund"] is FUNDS[0]
    assert result["match"].method == "ISIN"


def test_exact_code_matches_when_isin_is_missing():
    result = identify_fund(
        {"isin": None, "scheme_code": " exg 001 ", "scheme_code_namespace": " CATALOG-V1 ", "scheme_name": "Unrelated", "amc": "Example AMC", "plan": "Direct Growth"},
        FUNDS,
    )

    assert result["fund"] is FUNDS[0]
    assert result["match"].method == "CODE"
    assert result["match"].confidence == 100.0


def test_fuzzy_name_match_returns_confidence():
    result = identify_fund(
        {"scheme_name": "  example   growth fund direct "},
        FUNDS,
    )

    assert result["fund"] is FUNDS[0]
    assert result["match"].method == "FUZZY_NAME"
    assert result["match"].confidence >= FUZZY_NAME_THRESHOLD
    assert result["match"].assumption is True


def test_low_confidence_name_remains_unmatched():
    result = identify_fund({"scheme_name": "Unrelated Equity Plan"}, FUNDS)

    assert result["fund"] is None
    assert result["match"].method == "NONE"
    assert result["match"].confidence < FUZZY_NAME_THRESHOLD
    assert result["reason"] == "scheme_name_below_threshold"


def test_ambiguous_fuzzy_candidates_remain_unmatched():
    funds = [
        {"scheme_name": "Exact Same Fund Name", "isin": "ID1", "scheme_code": "C1"},
        {"scheme_name": "Exact Same Fund Name", "isin": "ID2", "scheme_code": "C2"},
    ]
    result = identify_fund({"scheme_name": "Exact Same Fund Name"}, funds)

    assert result["fund"] is None
    assert result["match"].method == "NONE"
    assert result["reason"] == "ambiguous_scheme_name"


def test_ambiguous_exact_isin_is_not_selected():
    funds = [dict(FUNDS[0]), dict(FUNDS[0])]
    result = identify_fund({"isin": "INF000EXAMPLE1"}, funds)

    assert result["fund"] is None
    assert result["match"].method == "NONE"
    assert result["reason"] == "ambiguous_isin"


def test_missing_isin_and_scheme_code_can_still_be_left_unmatched():
    result = identify_fund({"isin": None, "scheme_code": "", "scheme_name": "Unknown Fund"}, FUNDS)

    assert result["fund"] is None
    assert result["match"].method == "NONE"


def test_matching_layer_returns_method_and_confidence_without_nav_comparison():
    scheme = {"isin": "INF000EXAMPLE1", "nav": 99.0}
    result = match_schemes([scheme], FUNDS)

    assert result["matched_count"] == 1
    assert result["matched"][0]["match"]["method"] == "ISIN"
    assert result["matched"][0]["match"]["confidence"] == 100.0
    assert "nav_comparison" not in result["matched"][0]


def test_service_preserves_existing_summary_contract_and_comparison():
    scheme = {
        "isin": "INF000ARB001",
        "nav": 99.0,
        "opening_units": 0,
        "closing_units": 0,
        "valuation": 0,
        "transactions": [],
    }

    result = match_funds({"schemes": [scheme]})

    assert set(result) == {
        "matched", "unmatched", "total_schemes", "matched_count", "unmatched_count"
    }
    assert result["matched"][0]["match_method"] == "ISIN"
    assert result["matched"][0]["match_confidence"] == 100.0
    assert result["matched"][0]["nav_comparison"]["cas_nav"] == 99.0


def test_unmatched_scheme_is_preserved_and_has_none_match_details():
    scheme = {
        "scheme_name": "Unknown Fund",
        "isin": None,
        "scheme_code": None,
        "nav": 10.0,
        "opening_units": 0,
        "closing_units": 0,
        "valuation": 0,
        "transactions": [],
    }

    result = match_schemes([scheme], FUNDS)

    assert result["unmatched"] == [scheme]
    assert result["unmatched"][0]["scheme_name"] == scheme["scheme_name"]
    assert result["match_results"][0]["cas_scheme"] == scheme
    assert result["match_results"][0]["match"]["method"] == "NONE"
import pytest



def test_scheme_code_without_matching_namespace_is_not_used():
    result = identify_fund(
        {"scheme_code": "EXG001", "scheme_code_namespace": "catalog-v2"},
        FUNDS,
    )
    assert result["fund"] is None
    assert result["reason"] == "scheme_code_not_found"


def test_scheme_code_without_namespace_is_not_used():
    result = identify_fund({"scheme_code": "EXG001"}, FUNDS)
    assert result["fund"] is None
    assert result["reason"] == "scheme_code_namespace_missing"


def test_scheme_code_metadata_conflict_is_not_selected():
    result = identify_fund(
        {
            "scheme_code": "EXG001",
            "scheme_code_namespace": "catalog-v1",
            "amc": "Different AMC",
            "plan": "Direct Growth",
        },
        FUNDS,
    )
    assert result["fund"] is None
    assert result["reason"] == "scheme_code_metadata_conflict"


def test_duplicate_namespaced_reference_codes_are_ambiguous():
    result = identify_fund(
        {"scheme_code": "EXG001", "scheme_code_namespace": "catalog-v1"},
        [FUNDS[0], {**FUNDS[0], "isin": "OTHER-ISIN"}],
    )
    assert result["fund"] is None
    assert result["reason"] == "ambiguous_scheme_code"


def test_present_unknown_isin_is_not_overridden_by_fuzzy_name():
    result = identify_fund(
        {"isin": "UNKNOWN", "scheme_name": FUNDS[0]["scheme_name"]},
        FUNDS,
    )
    assert result["fund"] is None
    assert result["reason"] == "isin_not_found"


def test_invalid_identifier_inputs_are_rejected():
    with pytest.raises(TypeError, match="scheme must be a dictionary"):
        identify_fund(None, FUNDS)
    with pytest.raises(TypeError, match="reference_funds must be"):
        identify_fund({}, None)


def test_matcher_keeps_ambiguous_fuzzy_candidates_unmatched():
    funds = [
        {"scheme_name": "Example Balanced Growth Fund", "isin": "ID1"},
        {"scheme_name": "Example Balanced Growth Fund", "isin": "ID2"},
    ]
    result = match_schemes(
        [{"scheme_name": "Example Balanced Growth Fund"}], funds
    )
    assert result["matched"] == []
    assert result["unmatched_count"] == 1
    assert result["match_results"][0]["reason"] == "ambiguous_scheme_name"

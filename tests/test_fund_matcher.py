import copy
import json
from collections import Counter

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
        "isin": "TEST001", "nav": 12.25, "scheme_name": "Reference"
    }
    assert result["matched"][0]["nav_comparison"] == {
        "cas_nav": 12.5, "reference_nav": 12.25, "difference": 0.25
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
        "cas_nav": 11.5, "reference_nav": 11.23, "difference": 0.27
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
    assert build_reference_index(rows)["TEST001"]["nav"] == 12.25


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
    assert [row["nav_comparison"]["difference"] for row in result["matched"]] == [0.5, 0.6]


@pytest.mark.parametrize(
    "scheme,reference_data,reason",
    [
        (_cas_scheme(isin="", folio="FOL-MISSING"), [{"isin": "OTHER", "nav": 1}], "missing_isin"),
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
    schemes.append(_cas_scheme(isin=None, folio="MISSING-ISIN"))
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

    serialized = json.dumps(result, allow_nan=False, sort_keys=True)
    repeated_serialized = json.dumps(
        match_funds(cas_data, reference_data=reference_data),
        allow_nan=False,
        sort_keys=True,
    )
    assert serialized == repeated_serialized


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


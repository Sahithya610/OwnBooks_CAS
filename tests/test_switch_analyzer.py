
from app.services.switch_analyzer import identify_switch_candidates


def test_identify_switch_candidates():
    cas_data = {
        "schemes": [
            {
                "scheme_name": "Equity Growth Fund",
                "isin": "INF001",
                "amc": "ABC Mutual Fund",
                "valuation": 10000,
                "closing_units": 100
            },
            {
                "scheme_name": "Debt Fund",
                "isin": "INF002",
                "amc": "XYZ Mutual Fund",
                "valuation": 15000,
                "closing_units": 150
            }
        ]
    }

    matching_result = {
        "unmatched": cas_data["schemes"]
    }

    result = identify_switch_candidates(cas_data, matching_result)

    assert len(result["candidates"]) == 2
    assert result["total_potential_value"] == 25000


def test_identify_switch_candidates_with_missing_valuation():
    cas_data = {"schemes": []}

    matching_result = {
        "unmatched": [
            {
                "scheme_name": "Equity Fund",
                "isin": "INF003",
                "amc": "ABC Mutual Fund",
                "valuation": None,
                "closing_units": 100
            }
        ]
    }

    result = identify_switch_candidates(cas_data, matching_result)

    assert len(result["candidates"]) == 1
    assert result["total_potential_value"] == 0

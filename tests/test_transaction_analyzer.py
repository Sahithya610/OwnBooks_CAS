
import pytest

from app.services.transaction_analyzer import analyze_transactions
from app.extraction.cas_validator import validate_cas
from app.extraction.cas_parser import parse_cas_text

def test_analyze_transactions():
    cas_data = {
        "investor_name": "Demo Investor",
        "schemes": [
            {
                "scheme_name": "Bluechip Fund",
                "nav": 20,
                "closing_units": 80,
                "transactions": [
                    {
                        "type": "Purchase",
                        "amount": 2000,
                        "units": 100
                    },
                    {
                        "type": "Redemption",
                        "amount": -400,
                        "units": -20
                    }
                ]
            }
        ]
    }

    result = analyze_transactions(cas_data)

    assert result["investor_name"] == "Demo Investor"
    assert result["total_invested_amount"] == 1600
    assert result["total_current_value"] == 1600

    summary = result["scheme_summaries"][0]

    assert summary["net_units"] == 80
    assert summary["current_value"] == 1600
    assert summary["closing_units"] == 80
    assert summary["units_difference"] == 0
    assert summary["units_match"] is True


def test_analyze_transactions_without_closing_units():
    cas_data = {
        "investor_name": "Demo Investor",
        "schemes": [
            {
                "scheme_name": "Bluechip Fund",
                "nav": 20,
                "transactions": [
                    {"type": "Purchase", "amount": 2000, "units": 100},
                    {"type": "Redemption", "amount": -400, "units": -20},
                ],
            }
        ],
    }

    result = analyze_transactions(cas_data)
    summary = result["scheme_summaries"][0]

    assert summary["total_purchase_amount"] == 2000
    assert summary["total_redemption_amount"] == -400
    assert summary["net_invested_amount"] == 1600
    assert summary["net_units"] == 80
    assert summary["current_value"] == 1600
    assert summary["closing_units"] is None
    assert summary["units_difference"] is None
    assert summary["units_match"] is None


def test_analyze_transactions_includes_opening_holdings_in_current_value():
    cas_data = {
        "investor_name": "Demo Investor",
        "schemes": [
            {
                "scheme_name": "Bluechip Fund",
                "opening_units": 40,
                "closing_units": 120,
                "nav": 20,
                "transactions": [
                    {"type": "Purchase", "amount": 2000, "units": 100},
                    {"type": "Redemption", "amount": -400, "units": -20},
                ],
            }
        ],
    }

    result = analyze_transactions(cas_data)
    summary = result["scheme_summaries"][0]

    assert result["total_invested_amount"] == 1600
    assert result["total_current_value"] == 2400
    assert summary["net_units"] == 80
    assert summary["current_value"] == 2400
    assert summary["units_difference"] == 0
    assert summary["units_match"] is True


def test_analyze_transactions_counts_sip_as_external_and_excludes_switch_cashflows():
    cas_data = {
        "investor_name": "Demo Investor",
        "schemes": [
            {
                "scheme_name": "Bluechip Fund",
                "opening_units": 10,
                "closing_units": 37.5,
                "nav": 2,
                "transactions": [
                    {"type": "Purchase", "amount": 200, "units": 20},
                    {"type": "SIP", "amount": 100, "units": 10},
                    {"type": "Switch-In", "amount": 50, "units": 5},
                    {"type": "Switch Out", "amount": -50, "units": -5},
                    {"type": "Redemption", "amount": -25, "units": -2.5},
                ],
            }
        ],
    }

    result = analyze_transactions(cas_data)
    summary = result["scheme_summaries"][0]

    assert result["total_invested_amount"] == pytest.approx(275)
    assert summary["total_sip_amount"] == pytest.approx(100)
    assert summary["total_switch_in_amount"] == pytest.approx(50)
    assert summary["total_switch_out_amount"] == pytest.approx(-50)
    assert summary["net_invested_amount"] == pytest.approx(275)
    assert summary["net_units"] == pytest.approx(27.5)
    assert result["total_current_value"] == pytest.approx(75)
    assert summary["units_match"] is True


@pytest.mark.parametrize(
    "transaction_type, amount, units, invalid_field",
    [
        ("Purchase", -100, 10, "amount"),
        ("SIP", 100, -10, "units"),
        ("Switch-In", -100, 10, "amount"),
        ("Redemption", 100, -10, "amount"),
        ("Switch Out", -100, 10, "units"),
    ],
)
def test_validator_rejects_transaction_signs_inconsistent_with_type(
    transaction_type, amount, units, invalid_field
):
    cas_data = {
        "schemes": [
            {
                "scheme_name": "Bluechip Fund",
                "isin": "INF000CDF001",
                "opening_units": 0,
                "closing_units": units,
                "nav": 10,
                "valuation": units * 10,
                "transactions": [
                    {
                        "date": "01-04-2026",
                        "type": transaction_type,
                        "amount": amount,
                        "units": units,
                        "nav": 10,
                    }
                ],
            }
        ]
    }

    errors = validate_cas(cas_data)
    assert any("Incorrect transaction sign" in error and invalid_field in error for error in errors)


def test_validator_reports_unsupported_transaction_type():
    cas_data = {
        "schemes": [
            {
                "scheme_name": "Bluechip Fund",
                "isin": "INF000CDF001",
                "opening_units": 0,
                "closing_units": 10,
                "nav": 10,
                "valuation": 100,
                "transactions": [
                    {
                        "date": "01-04-2026",
                        "type": "Transfer",
                        "amount": 100,
                        "units": 10,
                        "nav": 10,
                    }
                ],
            }
        ]
    }

    errors = validate_cas(cas_data)
    assert any("Unsupported transaction type 'Transfer'" in error for error in errors)


def test_parser_preserves_unsupported_multiword_transaction_type_for_validation():
    text = """Investor Name: Demo Investor
PAN: ABCDE1234F
Statement Period: 01-Apr-2026 to 30-Jun-2026
Cedar Bluechip Fund | Cedar Mutual Fund
Folio FOL10001 ISIN INF000CDF001
Code CDF001 AMC Cedar Mutual Fund
Opening Units 0 Closing Units 10
NAV 10 Valuation 100
Date Type Amount Units NAV
01-04-2026 Special Transfer 100 10 10
"""

    parsed = parse_cas_text(text)
    transaction = parsed["schemes"][0]["transactions"][0]

    assert transaction["type"] == "Special Transfer"
    errors = validate_cas(parsed)
    assert any("Unsupported transaction type 'Special Transfer'" in error for error in errors)


def _valid_financial_cas():
    return {
        "schemes": [
            {
                "scheme_name": "Bluechip Fund",
                "folio": "FOL10001",
                "isin": "INF000CDF001",
                "opening_units": 0,
                "closing_units": 10,
                "nav": 10,
                "valuation": 100,
                "transactions": [
                    {
                        "date": "01-04-2026",
                        "type": "Purchase",
                        "amount": 100,
                        "units": 10,
                        "nav": 10,
                    }
                ],
            }
        ]
    }


@pytest.mark.parametrize(
    "path, value, field_name",
    [
        (("scheme", "nav"), 0, "nav"),
        (("scheme", "nav"), -1, "nav"),
        (("scheme", "nav"), float("nan"), "nav"),
        (("scheme", "nav"), float("inf"), "nav"),
        (("scheme", "opening_units"), -1, "opening_units"),
        (("scheme", "closing_units"), -1, "closing_units"),
        (("scheme", "valuation"), -1, "valuation"),
        (("scheme", "nav"), "not-a-number", "nav"),
        (("transaction", "amount"), "malformed", "amount"),
        (("transaction", "amount"), ["malformed"], "amount"),
        (("transaction", "units"), float("inf"), "units"),
        (("transaction", "nav"), 0, "transaction_nav"),
    ],
)
def test_validator_reports_invalid_financial_fields_with_scheme_and_folio(
    path, value, field_name
):
    cas_data = _valid_financial_cas()
    scheme = cas_data["schemes"][0]
    if path[0] == "scheme":
        scheme[path[1]] = value
    else:
        scheme["transactions"][0][path[1]] = value

    errors = validate_cas(cas_data)
    matching_errors = [error for error in errors if f"field '{field_name}'" in error]
    assert matching_errors, f"No error for {field_name}: {errors!r}"
    assert any("Bluechip Fund" in error and "folio FOL10001" in error for error in matching_errors)


def test_validation_distinguishes_missing_opening_units_from_zero():
    cas_data = _valid_financial_cas()
    scheme = cas_data["schemes"][0]
    scheme["opening_units"] = None
    scheme["closing_units"] = 9
    scheme["valuation"] = 90

    assert not any("does not reconcile" in error for error in validate_cas(cas_data))

    scheme["opening_units"] = 0
    errors = validate_cas(cas_data)
    assert any("field 'closing_units' does not reconcile" in error for error in errors)


def test_analyzer_refuses_financially_invalid_cas_data():
    cas_data = _valid_financial_cas()
    cas_data["schemes"][0]["nav"] = float("nan")

    with pytest.raises(ValueError, match="Cannot analyze financially invalid CAS data"):
        analyze_transactions(cas_data)


def test_parser_preserves_malformed_financial_text_for_validation():
    text = """Investor Name: Demo Investor
PAN: ABCDE1234F
Statement Period: 01-Apr-2026 to 30-Jun-2026
Scheme Name: Cedar Bluechip Fund
AMC: Cedar Mutual Fund
Folio: FOL10001 ISIN: INF000CDF001
Closing Units: 10 Opening Units: 0
Valuation: 100 NAV: not-a-number
Type Date Amount Units NAV
Purchase 01/Apr/2026 not-an-amount 10 10
"""

    parsed = parse_cas_text(text)
    scheme = parsed["schemes"][0]

    assert scheme["nav"] == "not-a-number"
    assert scheme["transactions"][0]["amount"] == "not-an-amount"
    errors = validate_cas(parsed)
    assert any("field 'nav' must be numeric" in error for error in errors)
    assert any("field 'amount' must be numeric" in error for error in errors)
    with pytest.raises(ValueError, match="Cannot analyze financially invalid CAS data"):
        analyze_transactions(parsed)

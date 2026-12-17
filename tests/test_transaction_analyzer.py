
from app.services.transaction_analyzer import analyze_transactions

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

from app.normalization.normalize import normalize_cas_data


def test_normalize_cas_data_preserves_original_fields():
    cas_data = {
        "investor_name": "Demo Investor",
        "pan": "ABCDE1234F",
        "schemes": [
            {
                "amc": "Sunrise Mutual Fund",
                "scheme_name": " Sunrise Bluechip Fund - Direct Growth ",
                "scheme_code": "SRB001",
                "isin": "INF000A01001",
                "folio": "12345678",
                "closing_units": 150.0,
                "nav": 125.50,
                "valuation": 18825.0,
                "transactions": [
                    {
                        "date": "01-04-2026",
                        "type": "Purchase",
                        "amount": 10000.0,
                        "units": 100.0,
                        "nav": 100.0
                    }
                ]
            }
        ]
    }

    normalized_data = normalize_cas_data(cas_data)

    assert normalized_data["investor_name"] == "Demo Investor"
    assert normalized_data["pan"] == "ABCDE1234F"
    assert len(normalized_data["schemes"]) == 1

    scheme = normalized_data["schemes"][0]

    assert scheme["normalized_scheme_name"] == "sunrise bluechip fund - direct growth"
    assert scheme["scheme_name"] == " Sunrise Bluechip Fund - Direct Growth "
    assert scheme["isin"] == "INF000A01001"
    assert scheme["amc"] == "Sunrise Mutual Fund"
    assert scheme["valuation"] == 18825.0
    assert len(scheme["transactions"]) == 1
    
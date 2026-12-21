from pathlib import Path

import pytest

from app.extraction.cas_parser import CASParseError, parse_cas_text
from app.extraction.pdf_reader import extract_text_from_pdf
from app.extraction.cas_validator import validate_cas


SAMPLE_DIR = Path(__file__).resolve().parents[1] / "data" / "sample"


@pytest.fixture
def parse_sample_pdf():
    def _parse(filename):
        pdf_path = SAMPLE_DIR / filename
        text = extract_text_from_pdf(str(pdf_path))
        return parse_cas_text(text)

    return _parse


def test_demo_pdf_investor_details(parse_sample_pdf):
    cas_data = parse_sample_pdf("cas_demo.pdf")

    assert cas_data["investor_name"] == "Demo Investor"
    assert cas_data["pan"] == "ABCDE1234F"


def test_all_sample_pdfs_parse_three_schemes(parse_sample_pdf):
    for filename in (
        "cas_demo.pdf",
        "cas_missing_isin.pdf",
        "cas_duplicate_transaction.pdf",
    ):
        assert len(parse_sample_pdf(filename)["schemes"]) == 3


def test_demo_pdf_parses_scheme_metadata_and_valuation(parse_sample_pdf):
    schemes = parse_sample_pdf("cas_demo.pdf")["schemes"]

    assert schemes == [
        {
            "amc": "Sunrise Mutual Fund",
            "scheme_name": "Sunrise Bluechip Fund - Direct Growth",
            "scheme_code": "SRB001",
            "isin": "INF000A01001",
            "folio": "12345678",
            "opening_units": None,
            "closing_units": 150.0,
            "nav": 125.5,
            "valuation": 18825.0,
            "transactions": [
                {
                    "date": "01-04-2026",
                    "type": "Purchase",
                    "amount": 10000.0,
                    "units": 100.0,
                    "nav": 100.0,
                },
                {
                    "date": "10-04-2026",
                    "type": "Purchase",
                    "amount": 5000.0,
                    "units": 50.0,
                    "nav": 100.0,
                },
                {
                    "date": "15-05-2026",
                    "type": "Redemption",
                    "amount": -2000.0,
                    "units": -20.0,
                    "nav": 100.0,
                },
                {
                    "date": "01-06-2026",
                    "type": "Purchase",
                    "amount": 2000.0,
                    "units": 20.0,
                    "nav": 100.0,
                },
            ],
        },
        {
            "amc": "Sunrise Mutual Fund",
            "scheme_name": "Sunrise Midcap Fund - Direct Growth",
            "scheme_code": "SRM002",
            "isin": "INF000A01002",
            "folio": "12345679",
            "opening_units": None,
            "closing_units": 250.0,
            "nav": 85.0,
            "valuation": 21250.0,
            "transactions": [
                {
                    "date": "02-04-2026",
                    "type": "Purchase",
                    "amount": 8000.0,
                    "units": 100.0,
                    "nav": 80.0,
                },
                {
                    "date": "12-04-2026",
                    "type": "Purchase",
                    "amount": 4000.0,
                    "units": 50.0,
                    "nav": 80.0,
                },
                {
                    "date": "15-05-2026",
                    "type": "Purchase",
                    "amount": 4000.0,
                    "units": 50.0,
                    "nav": 80.0,
                },
                {
                    "date": "01-06-2026",
                    "type": "Purchase",
                    "amount": 4000.0,
                    "units": 50.0,
                    "nav": 80.0,
                },
            ],
        },
        {
            "amc": "Horizon Mutual Fund",
            "scheme_name": "Horizon Balanced Advantage Fund - Direct Growth",
            "scheme_code": "HBA003",
            "isin": "INF000A01003",
            "folio": "87654321",
            "opening_units": None,
            "closing_units": 100.0,
            "nav": 200.0,
            "valuation": 20000.0,
            "transactions": [
                {
                    "date": "01-04-2026",
                    "type": "Purchase",
                    "amount": 5000.0,
                    "units": 25.0,
                    "nav": 200.0,
                },
                {
                    "date": "10-04-2026",
                    "type": "Purchase",
                    "amount": 5000.0,
                    "units": 25.0,
                    "nav": 200.0,
                },
                {
                    "date": "15-05-2026",
                    "type": "Purchase",
                    "amount": 5000.0,
                    "units": 25.0,
                    "nav": 200.0,
                },
                {
                    "date": "01-06-2026",
                    "type": "Purchase",
                    "amount": 5000.0,
                    "units": 25.0,
                    "nav": 200.0,
                },
            ],
        },
    ]


def test_missing_isin_is_parsed_as_empty_string(parse_sample_pdf):
    schemes = parse_sample_pdf("cas_missing_isin.pdf")["schemes"]
    midcap = next(
        scheme
        for scheme in schemes
        if scheme["scheme_name"] == "Sunrise Midcap Fund - Direct Growth"
    )

    assert midcap["isin"] == ""
    assert midcap["closing_units"] == 250.0


def test_duplicate_transaction_is_preserved_and_validator_detects_it(parse_sample_pdf):
    cas_data = parse_sample_pdf("cas_duplicate_transaction.pdf")
    bluechip = cas_data["schemes"][0]
    duplicate = bluechip["transactions"][-1]

    assert duplicate == bluechip["transactions"][0]
    assert len(bluechip["transactions"]) == 5
    assert any(
        "Duplicate transaction found in Sunrise Bluechip Fund - Direct Growth"
        in error
        for error in validate_cas(cas_data)
    )


def test_empty_input_raises_parse_error():
    with pytest.raises(CASParseError, match="empty"):
        parse_cas_text("")


def test_unrecognized_text_raises_parse_error():
    with pytest.raises(ValueError, match="Unsupported or unrecognized CAS layout"):
        parse_cas_text("This is not a CAS report.")


def test_field_details_without_scheme_heading_raises_parse_error():
    with pytest.raises(CASParseError, match="AMC name and scheme name"):
        parse_cas_text("Field Details")


def test_field_details_preceded_by_investor_metadata_raises_parse_error():
    malformed_text = "Investor Name: Test Investor\nPAN: TESTP1234Q\nField Details"

    with pytest.raises(CASParseError, match="AMC name and scheme name"):
        parse_cas_text(malformed_text)


def test_non_numeric_closing_units_raise_value_error():
    malformed_text = """AMC
Scheme Name
Field Details
Closing Units not-a-number
"""

    with pytest.raises(ValueError):
        parse_cas_text(malformed_text)


VALID_CAS_TEXT = """Investor Name: Test Investor
PAN: TESTP1234Q
Test AMC
Test Scheme
Field Details
Scheme Code TEST001
ISIN TESTISIN001
Folio TESTFOLIO001
Closing Units 10.0
NAV 2.0
Valuation 20.0
Transaction History
Date Type Amount Units NAV
01-01-2026 Purchase 20.0 10.0 2.0
"""


@pytest.mark.parametrize("whitespace", [" ", "\n", "\t\n  "])
def test_whitespace_only_input_raises_parse_error(whitespace):
    with pytest.raises(CASParseError, match="empty"):
        parse_cas_text(whitespace)


@pytest.mark.parametrize(
    "field_line,field_name",
    [
        ("Closing Units 10.0", "Closing Units"),
        ("NAV 2.0", "NAV"),
        ("Valuation 20.0", "Valuation"),
    ],
)
def test_missing_required_numeric_field_raises_parse_error(field_line, field_name):
    malformed_text = VALID_CAS_TEXT.replace(f"{field_line}\n", "", 1)

    with pytest.raises(CASParseError, match=f"Missing required numeric field '{field_name}'"):
        parse_cas_text(malformed_text)


@pytest.mark.parametrize(
    "field_line",
    [
        "Closing Units invalid",
        "NAV invalid",
        "Valuation invalid",
        "Closing Units nan",
        "NAV inf",
        "Valuation -inf",
    ],
)
def test_invalid_or_non_finite_numeric_value_raises_parse_error(field_line):
    field_name = field_line.split(maxsplit=1)[0]
    original = next(
        line for line in VALID_CAS_TEXT.splitlines()
        if line.startswith(field_name)
    )
    malformed_text = VALID_CAS_TEXT.replace(original, field_line, 1)

    with pytest.raises(CASParseError, match="Invalid numeric value|non-finite"):
        parse_cas_text(malformed_text)


@pytest.mark.parametrize(
    "field_line",
    ["Closing Units", "NAV", "Valuation"],
)
def test_numeric_field_without_value_raises_parse_error(field_line):
    original = next(
        line for line in VALID_CAS_TEXT.splitlines()
        if line.startswith(field_line)
    )
    malformed_text = VALID_CAS_TEXT.replace(original, field_line, 1)

    with pytest.raises(CASParseError, match="Missing numeric value"):
        parse_cas_text(malformed_text)


@pytest.mark.parametrize(
    "bad_transaction",
    [
        "01-01-2026 Purchase 20.0",
        "not a transaction row",
    ],
)
def test_unexpected_transaction_line_raises_parse_error(bad_transaction):
    malformed_text = VALID_CAS_TEXT.replace(
        "01-01-2026 Purchase 20.0 10.0 2.0", bad_transaction, 1
    )

    with pytest.raises(CASParseError, match="Malformed transaction line"):
        parse_cas_text(malformed_text)

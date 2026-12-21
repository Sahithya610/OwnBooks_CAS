from app.normalization.normalize import (
    normalize_amc_name,
    normalize_cas_data,
    normalize_folio,
    normalize_isin,
    normalize_pan,
    normalize_scheme_code,
    normalize_scheme_name,
    normalize_text,
)


def test_name_normalizers_trim_collapse_whitespace_and_casefold():
    assert normalize_scheme_name("  Sunrise\t Bluechip  Fund ") == "sunrise bluechip fund"
    assert normalize_amc_name("  ACME \n Asset   Management ") == "acme asset management"


def test_identifier_normalizers_remove_whitespace_and_uppercase():
    assert normalize_isin(" inf 000 a01001 ") == "INF000A01001"
    assert normalize_scheme_code(" sr  b001 ") == "SRB001"


def test_generic_text_normalizer_preserves_case_and_handles_empty_values():
    assert normalize_text("  Demo \t Investor  ") == "Demo Investor"
    assert normalize_text(None) is None
    assert normalize_text("") is None
    assert normalize_text(" \t ") is None
    assert normalize_scheme_name(None) is None
    assert normalize_amc_name("") is None
    assert normalize_isin(None) is None
    assert normalize_scheme_code("  ") is None


def test_normalize_cas_data_adds_normalized_fields_without_mutating_source():
    source = {
        "investor_name": "  Demo   Investor ",
        "pan": " abcd e1234f ",
        "schemes": [
            {
                "amc": " Sunrise   Mutual Fund ",
                "scheme_name": " Sunrise Bluechip Fund ",
                "scheme_code": " srb 001 ",
                "isin": " inf000 a01001 ",
                "folio": " Folio   123 ",
                "transactions": [{"type": "Purchase"}],
            }
        ],
    }

    normalized = normalize_cas_data(source)
    scheme = normalized["schemes"][0]

    assert normalized["normalized_investor_name"] == "Demo Investor"
    assert normalized["normalized_pan"] == "ABCDE1234F"
    assert scheme["normalized_amc"] == "sunrise mutual fund"
    assert scheme["normalized_scheme_name"] == "sunrise bluechip fund"
    assert scheme["normalized_scheme_code"] == "SRB001"
    assert scheme["normalized_isin"] == "INF000A01001"
    assert scheme["normalized_folio"] == "Folio 123"

    assert source["investor_name"] == "  Demo   Investor "
    assert source["pan"] == " abcd e1234f "
    assert source["schemes"][0]["scheme_name"] == " Sunrise Bluechip Fund "
    assert source["schemes"][0]["scheme_code"] == " srb 001 "
    assert source["schemes"][0]["isin"] == " inf000 a01001 "


def test_normalize_cas_data_handles_missing_text_fields():
    normalized = normalize_cas_data({"schemes": [{"scheme_name": None}]})

    assert normalized["normalized_investor_name"] is None
    assert normalized["normalized_pan"] is None
    assert normalized["schemes"][0]["normalized_amc"] is None
    assert normalized["schemes"][0]["normalized_scheme_name"] is None
    assert normalized["schemes"][0]["normalized_isin"] is None
    assert normalized["schemes"][0]["normalized_scheme_code"] is None
    assert normalized["schemes"][0]["normalized_folio"] is None


def test_financial_identifiers_keep_punctuation_and_meaningful_suffixes():
    assert normalize_isin(" inf-000 a01001 ") == "INF-000A01001"
    assert normalize_scheme_code(" 80-00.1 ") == "80-00.1"
    assert normalize_pan(" ab-cd e1234f ") == "AB-CDE1234F"
    assert normalize_folio(" Folio / A-01 ") == "Folio / A-01"
    assert normalize_scheme_name("Alpha - Direct Growth") != normalize_scheme_name(
        "Alpha - Regular Growth"
    )


def test_normalizers_accept_non_string_text_values_without_mutation():
    assert normalize_text(123) == "123"
    assert normalize_scheme_name(123) == "123"
    assert normalize_isin(None) is None


def test_normalize_cas_data_rejects_malformed_scheme_collections():
    import pytest

    with pytest.raises(TypeError, match="mapping"):
        normalize_cas_data(None)
    with pytest.raises(ValueError, match="schemes.*list"):
        normalize_cas_data({"schemes": {}})
    with pytest.raises(ValueError, match="scheme 1"):
        normalize_cas_data({"schemes": [None]})

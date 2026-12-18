import json
from datetime import datetime

import pytest

from app.extraction.cas_parser import parse_cas_text
from app.extraction.cas_validator import validate_cas
from app.extraction.pdf_reader import extract_text_from_pdf
from app.services.transaction_analyzer import analyze_transactions
from app.services.fund_matcher import match_funds
from app.services.switch_analyzer import identify_switch_candidates
from scripts.make_synthetic_cas import PASSWORD, build_cases, generate_dataset


FLOAT_REL_TOL = 1e-9
FLOAT_ABS_TOL = 1e-6


def _context(fixture, scheme=None, transaction_index=None):
    parts = [fixture]
    if scheme is not None:
        parts.append(f"scheme={scheme.get('scheme_name')!r}")
        parts.append(f"folio={scheme.get('folio')!r}")
        parts.append(f"ISIN={scheme.get('isin')!r}")
    if transaction_index is not None:
        parts.append(f"transaction_index={transaction_index}")
    return "[" + ", ".join(parts) + "]"


def _assert_equal(fixture, expected, actual, field, scheme=None, transaction_index=None):
    assert actual == expected, (
        f"{_context(fixture, scheme, transaction_index)} field={field}: "
        f"expected {expected!r}, actual {actual!r}"
    )


def _assert_number(fixture, expected, actual, field, scheme=None, transaction_index=None):
    assert actual == pytest.approx(expected, rel=FLOAT_REL_TOL, abs=FLOAT_ABS_TOL), (
        f"{_context(fixture, scheme, transaction_index)} field={field}: "
        f"expected {expected!r}, actual {actual!r}, "
        f"rel_tol={FLOAT_REL_TOL}, abs_tol={FLOAT_ABS_TOL}"
    )


def _iso_date(value):
    for date_format in ("%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(value, date_format).date().isoformat()
        except ValueError:
            pass
    raise AssertionError(f"Unrecognized extracted transaction date: {value!r}")


def _match_expected_scheme(fixture, expected_scheme, actual_schemes):
    folio = expected_scheme["folio"]
    isin = expected_scheme["isin"]
    candidates = [scheme for scheme in actual_schemes if scheme.get("folio") == folio]
    if isin:
        candidates = [scheme for scheme in candidates if scheme.get("isin") == isin]
    else:
        # Missing-ISIN fixture: use folio and scheme name as the stable available identity.
        candidates = [scheme for scheme in candidates if scheme.get("scheme_name") == expected_scheme["scheme_name"]]
    assert len(candidates) == 1, (
        f"{_context(fixture, expected_scheme)} scheme association: expected exactly "
        f"one matching parsed scheme, found {len(candidates)}"
    )
    return candidates[0]


def _assert_extraction_matches(fixture, expected, actual):
    _assert_equal(fixture, expected["investor"]["name"], actual.get("investor_name"), "investor_name")
    _assert_equal(fixture, expected["investor"]["pan"], actual.get("pan"), "pan")
    _assert_equal(fixture, expected["statement_period"], actual.get("statement_period"), "statement_period")
    _assert_equal(fixture, expected["scheme_count"], len(actual["schemes"]), "scheme_count")
    _assert_equal(
        fixture, expected["transaction_count"],
        sum(len(scheme["transactions"]) for scheme in actual["schemes"]),
        "transaction_count",
    )

    matched_actual_ids = set()
    for expected_scheme in expected["schemes"]:
        scheme_context = expected_scheme
        actual_scheme = _match_expected_scheme(fixture, expected_scheme, actual["schemes"])
        actual_id = id(actual_scheme)
        assert actual_id not in matched_actual_ids, (
            f"{_context(fixture, expected_scheme)} holding association reused one parsed "
            "scheme for multiple expected holdings"
        )
        matched_actual_ids.add(actual_id)
        for field in ("amc", "scheme_name", "scheme_code", "isin", "folio"):
            _assert_equal(fixture, expected_scheme[field], actual_scheme.get(field), field, scheme_context)
        for field in ("opening_units", "closing_units", "nav", "valuation"):
            _assert_number(fixture, expected_scheme[field], actual_scheme.get(field), field, scheme_context)

        expected_transactions = expected_scheme["transactions"]
        actual_transactions = actual_scheme["transactions"]
        _assert_equal(
            fixture, len(expected_transactions), len(actual_transactions),
            "transaction_count", scheme_context,
        )
        # Compare in source order and retain repeated identical records as separate entries.
        for index, (expected_tx, actual_tx) in enumerate(zip(expected_transactions, actual_transactions)):
            _assert_equal(
                fixture, expected_tx["date"], _iso_date(actual_tx["date"]),
                "date", scheme_context, index,
            )
            _assert_equal(
                fixture, expected_tx["type"], actual_tx.get("type"),
                "type", scheme_context, index,
            )
            for field in ("amount", "units", "nav"):
                _assert_number(
                    fixture, expected_tx[field], actual_tx.get(field),
                    field, scheme_context, index,
                )
    _assert_equal(fixture, len(actual["schemes"]), len(matched_actual_ids), "matched_scheme_count")


def test_generator_writes_pdf_and_source_expectations(tmp_path):
    generated = generate_dataset(tmp_path)
    assert len(generated) == 12
    for pdf_path, expected_path in generated:
        assert pdf_path.is_file() and pdf_path.stat().st_size > 0
        assert expected_path.is_file()
        expected = json.loads(expected_path.read_text(encoding="utf-8"))
        assert expected["scheme_count"] == len(expected["schemes"])
        assert expected["transaction_count"] == sum(s["transaction_count"] for s in expected["schemes"])
        assert PASSWORD not in expected_path.read_text(encoding="utf-8")


def test_valid_source_cases_have_consistent_financials():
    for name, case in build_cases().items():
        if name == "cas_invalid_values":
            continue
        for scheme in case["schemes"]:
            assert scheme["opening_units"] + sum(t["units"] for t in scheme["transactions"]) == pytest.approx(scheme["closing_units"])
            assert scheme["closing_units"] * scheme["nav"] == pytest.approx(scheme["valuation"])
            for tx in scheme["transactions"]:
                assert case["period"]["start"] <= tx["date"] <= case["period"]["end"]


@pytest.mark.parametrize("fixture, expected_error, password", [
    ("cas_demo", None, None),
    ("cas_multi_page", None, None),
    ("cas_opening_balance", None, None),
    ("cas_multiple_folios", None, None),
    ("cas_switch_transactions", None, None),
    ("cas_different_layout", None, None),
    ("cas_password_protected", None, PASSWORD),
    ("cas_empty", None, None),
    ("cas_invalid_values", "field 'nav'", None),
    ("cas_missing_isin", "Missing ISIN", None),
    ("cas_duplicate_transaction", "Duplicate transaction", None),
])
def test_parser_and_validator_on_supported_layouts(tmp_path, fixture, expected_error, password):
    generated = dict((pdf.stem, (pdf, expected)) for pdf, expected in generate_dataset(tmp_path))
    pdf_path, expected_path = generated[fixture]
    source = json.loads(expected_path.read_text(encoding="utf-8"))
    parsed = parse_cas_text(extract_text_from_pdf(str(pdf_path), password=password))
    _assert_extraction_matches(fixture, source, parsed)
    errors = validate_cas(parsed)
    if expected_error is None:
        assert errors == []
    else:
        assert any(expected_error in error for error in errors)

    if fixture == "cas_multiple_folios":
        analysis = analyze_transactions(parsed)
        expected_holding_ids = {
            (scheme["isin"], scheme["folio"])
            for scheme in source["schemes"]
        }
        actual_holding_ids = {
            (summary["isin"], summary["folio"])
            for summary in analysis["scheme_summaries"]
        }
        assert len(analysis["scheme_summaries"]) == source["scheme_count"]
        assert actual_holding_ids == expected_holding_ids
        assert analysis["total_invested_amount"] == pytest.approx(20000)
        assert analysis["total_current_value"] == pytest.approx(25100)
        assert sum(summary["current_value"] for summary in analysis["scheme_summaries"]) == pytest.approx(25100)

    if fixture == "cas_switch_transactions":
        analysis = analyze_transactions(parsed)
        parsed_types = [
            transaction["type"]
            for scheme in parsed["schemes"]
            for transaction in scheme["transactions"]
        ]
        assert parsed_types == ["Purchase", "SIP", "Switch Out", "Redemption", "Switch In"]
        assert analysis["total_invested_amount"] == pytest.approx(10500)
        assert analysis["total_current_value"] == pytest.approx(13067.5)
        summaries = {summary["folio"]: summary for summary in analysis["scheme_summaries"]}
        assert summaries["FOL30001"]["net_invested_amount"] == pytest.approx(10500)
        assert summaries["FOL30001"]["total_sip_amount"] == pytest.approx(1000)
        assert summaries["FOL30001"]["total_switch_out_amount"] == pytest.approx(-2000)
        assert summaries["FOL30002"]["net_invested_amount"] == pytest.approx(0)
        assert summaries["FOL30002"]["total_switch_in_amount"] == pytest.approx(2000)

    if fixture == "cas_empty":
        matching = match_funds(parsed)
        analysis = analyze_transactions(parsed)
        switches = identify_switch_candidates(parsed, matching)
        assert parsed["schemes"] == []
        assert matching == {
            "matched": [], "unmatched": [], "total_schemes": 0,
            "matched_count": 0, "unmatched_count": 0,
        }
        assert analysis["scheme_summaries"] == []
        assert analysis["total_invested_amount"] == 0
        assert analysis["total_current_value"] == 0
        assert switches == {"candidates": [], "total_potential_value": 0}


def test_known_unsupported_cases_are_reported_in_expectations():
    generated = generate_dataset()
    expectations = {expected.stem.removesuffix(".expected"): json.loads(expected.read_text(encoding="utf-8"))
                    for _, expected in generated}
    unsupported = {name for name, case in expectations.items() if case["parser_support"] == "known_unsupported"}
    assert unsupported == {
        "cas_scanned",
    }


def test_unsupported_text_layout_is_reported_explicitly():
    with pytest.raises(ValueError, match="Unsupported or unrecognized CAS layout"):
        parse_cas_text("Investor Name: Synthetic Investor\nPAN: ABCDE1234F\nUnrecognized report structure")

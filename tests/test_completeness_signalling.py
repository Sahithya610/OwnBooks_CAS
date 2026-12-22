"""Step 6C tests: reliable CAS statement completeness signalling."""

import pytest

from app.extraction.cas_parser import (
    CASParseError,
    parse_cas_text,
    statement_completeness_evidence,
)
from app.output.builder import build_cas_response
from app.services import cas_processor
from scripts.make_synthetic_cas import generate_dataset


def _generated(tmp_path):
    return {pdf.stem: pdf for pdf, _ in generate_dataset(tmp_path)}


def _process_pdf(tmp_path, fixture):
    pdf = _generated(tmp_path)[fixture]
    return cas_processor.process_cas_pdf(pdf, filename=f"{fixture}.pdf")


def test_fully_extracted_valid_statement_is_marked_complete(tmp_path):
    result = _process_pdf(tmp_path, "cas_demo")

    assert result["is_valid"] is True
    assert result["errors"] == []
    assert result["is_complete"] is True


def test_validation_failure_forces_incomplete_even_when_parsed(tmp_path):
    for fixture in ("cas_invalid_values", "cas_missing_isin"):
        result = _process_pdf(tmp_path, fixture)

        assert result["is_valid"] is False, fixture
        assert result["errors"], fixture
        assert result["is_complete"] is False, fixture
        assert result["matching_result"] is None, fixture


def test_valid_empty_statement_is_complete_not_incomplete(tmp_path):
    result = _process_pdf(tmp_path, "cas_empty")

    assert result["is_valid"] is True
    assert result["cas_data"]["schemes"] == []
    assert result["is_complete"] is True


def test_parser_evidence_is_unknown_for_external_parser_output():
    cas_data = {
        "investor_name": "Avery Example",
        "pan": "ABCDE1234F",
        "statement_period": {"start": "2026-04-01", "end": "2026-06-30"},
        "schemes": [{"scheme_name": "External Fund", "folio": "FOL-1"}],
    }

    assert statement_completeness_evidence("opaque payload text", cas_data) is None
    assert statement_completeness_evidence(None, cas_data) is None
    assert statement_completeness_evidence("irrelevant", None) is None


def test_external_parse_result_leaves_completeness_unknown(monkeypatch):
    # Structural parity with parser output (keys present, values null when
    # unknown) so downstream analyzers accept the payload, without inventing
    # investor data or supplying parser-backed completeness evidence.
    cas_data = {
        "investor_name": None,
        "pan": None,
        "statement_period": {"start": "2026-04-01", "end": "2026-06-30"},
        "schemes": [{
            "amc": "Example AMC",
            "scheme_name": "Example Fund",
            "scheme_code": None,
            "folio": None,
            "isin": "INF000EXAMPLE1",
            "opening_units": 10.0,
            "closing_units": 10.0,
            "nav": 10.0,
            "valuation": 100.0,
            "transactions": [],
        }],
    }
    monkeypatch.setattr(
        cas_processor, "extract_text_from_pdf", lambda *a, **k: "opaque text"
    )
    monkeypatch.setattr(cas_processor, "parse_cas_text", lambda text: cas_data)
    monkeypatch.setattr(cas_processor, "validate_cas", lambda data: [])

    result = cas_processor.process_cas_pdf("unused.pdf", "statement.pdf")

    assert result["is_valid"] is True
    # A successful parse with no parser-backed evidence must not claim
    # completeness; unknown stays unknown rather than defaulting to complete.
    assert result["is_complete"] is None
    assert result["transaction_analysis"]["scheme_summaries"][0]["isin"] == (
        "INF000EXAMPLE1"
    )


def test_valid_statement_with_unusable_period_is_conservatively_incomplete():
    text = (
        "SYNTHETIC CONSOLIDATED ACCOUNT STATEMENT\n"
        "Statement Period: 01-04-2026\n"
    )
    cas_data = parse_cas_text(text)

    assert cas_data["schemes"] == []
    assert "raw" in cas_data["statement_period"]
    assert statement_completeness_evidence(text, cas_data) is False

    result = {
        "filename": "period-only.pdf",
        "cas_data": cas_data,
        "errors": [],
        "is_valid": True,
        "is_complete": statement_completeness_evidence(text, cas_data),
        "matching_result": {"matched": [], "unmatched": []},
        "transaction_analysis": None,
        "switch_analysis": None,
    }
    assert result["is_complete"] is False


def test_statement_without_period_marker_cannot_be_assessed_complete():
    text = "SYNTHETIC CONSOLIDATED ACCOUNT STATEMENT\nNo other content\n"

    with pytest.raises(CASParseError):
        parse_cas_text(text)

    assert statement_completeness_evidence(
        text, {"schemes": [], "statement_period": None}
    ) is None


def test_unrecognized_layout_fails_parsing_so_completeness_stays_unknown():
    text = "Random brochure text without CAS structure.\nAnother line.\n"

    with pytest.raises(CASParseError):
        parse_cas_text(text)

    assert statement_completeness_evidence(text, {"schemes": []}) is None


def test_v2_response_propagates_explicit_completeness(tmp_path):
    result = _process_pdf(tmp_path, "cas_demo")

    response = build_cas_response(result)
    assert response.is_complete is True

    incomplete = dict(result)
    incomplete["is_complete"] = False
    assert build_cas_response(incomplete).is_complete is False

    unknown = dict(result)
    unknown["is_complete"] = None
    assert build_cas_response(unknown).is_complete is None


def test_v2_response_rejects_non_boolean_completeness(tmp_path):
    result = _process_pdf(tmp_path, "cas_demo")
    malformed = dict(result)
    malformed["is_complete"] = "yes"

    with pytest.raises(ValueError, match="is_complete"):
        build_cas_response(malformed)


def test_legacy_result_without_completeness_field_keeps_unknown(tmp_path):
    result = _process_pdf(tmp_path, "cas_demo")
    legacy = dict(result)
    legacy.pop("is_complete")

    response = build_cas_response(legacy)
    assert response.is_complete is None

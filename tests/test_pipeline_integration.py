"""Exercise synthetic statements through the complete upload processing path."""

import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from scripts.make_synthetic_cas import PASSWORD, generate_dataset


_FIXTURE_EXPECTED_ERRORS = {
    "cas_invalid_values": "field 'nav'",
    "cas_missing_isin": "Missing ISIN",
    "cas_duplicate_transaction": "Duplicate transaction",
}


@pytest.mark.parametrize("fixture", [
    "cas_demo", "cas_multi_page", "cas_missing_isin",
    "cas_duplicate_transaction", "cas_password_protected",
    "cas_opening_balance", "cas_different_layout", "cas_multiple_folios",
    "cas_switch_transactions", "cas_invalid_values", "cas_empty", "cas_scanned",
])
def test_synthetic_fixtures_through_upload_pipeline(tmp_path, fixture, monkeypatch):
    generated = {pdf.stem: (pdf, expected) for pdf, expected in generate_dataset(tmp_path)}
    pdf_path, expected_path = generated[fixture]
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    form_data = {"password": PASSWORD} if fixture == "cas_password_protected" else None
    if fixture in _FIXTURE_EXPECTED_ERRORS:
        from app.services import cas_processor

        def downstream_must_not_run(*args, **kwargs):
            pytest.fail(f"Invalid fixture {fixture} reached downstream analysis")

        monkeypatch.setattr(cas_processor, "match_funds", downstream_must_not_run)
        monkeypatch.setattr(cas_processor, "analyze_transactions", downstream_must_not_run)
        monkeypatch.setattr(cas_processor, "identify_switch_candidates", downstream_must_not_run)

    with TestClient(app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": (pdf_path.name, pdf_path.read_bytes(), "application/pdf")},
            data=form_data,
        )

    if fixture == "cas_scanned":
        assert response.status_code == 400, response.text
        assert "OCR is required" in response.json()["detail"]
        return

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["filename"] == pdf_path.name
    assert result["cas_data"]["investor_name"] == expected["investor"]["name"]
    assert result["cas_data"]["pan"] == expected["investor"]["pan"]
    assert len(result["cas_data"]["schemes"]) == expected["scheme_count"]
    assert sum(len(s["transactions"]) for s in result["cas_data"]["schemes"]) == expected["transaction_count"]
    assert PASSWORD not in response.text

    expected_error = _FIXTURE_EXPECTED_ERRORS.get(fixture)
    if expected_error:
        assert result["is_valid"] is False
        assert any(expected_error in error for error in result["errors"])
        # Validation is a gate: invalid data never reaches any financial stage.
        assert result["matching_result"] is None
        assert result["transaction_analysis"] is None
        assert result["switch_analysis"] is None
        return

    assert result["errors"] == []
    assert result["is_valid"] is True
    parsed_schemes = result["cas_data"]["schemes"]
    analyses = result["transaction_analysis"]["scheme_summaries"]
    assert len(analyses) == expected["scheme_count"]

    # Key by both folio and ISIN so repeated ISINs remain independent holdings.
    scheme_by_id = {(s.get("folio"), s.get("isin")): s for s in parsed_schemes}
    analysis_by_id = {(s.get("folio"), s.get("isin")): s for s in analyses}
    assert len(scheme_by_id) == expected["scheme_count"]
    assert len(analysis_by_id) == expected["scheme_count"]
    for source in expected["schemes"]:
        holding_id = (source["folio"], source["isin"])
        assert holding_id in scheme_by_id
        assert holding_id in analysis_by_id
        extracted = scheme_by_id[holding_id]
        summary = analysis_by_id[holding_id]
        assert extracted["scheme_name"] == source["scheme_name"]
        assert extracted["closing_units"] == pytest.approx(source["closing_units"])
        assert extracted["nav"] == pytest.approx(source["nav"])
        assert extracted["valuation"] == pytest.approx(source["valuation"])
        assert summary["current_value"] == pytest.approx(source["valuation"])
        assert summary["closing_units"] == pytest.approx(source["closing_units"])
        assert summary["units_match"] is True

    external_amounts = sum(
        transaction["amount"]
        for scheme in expected["schemes"]
        for transaction in scheme["transactions"]
        if transaction["type"].lower() in {"purchase", "sip", "redemption"}
    )
    current_value = sum(scheme["valuation"] for scheme in expected["schemes"])
    assert result["transaction_analysis"]["total_invested_amount"] == pytest.approx(external_amounts)
    assert result["transaction_analysis"]["total_current_value"] == pytest.approx(current_value)

    matching = result["matching_result"]
    assert set(matching) == {
        "matched", "unmatched", "total_schemes", "matched_count", "unmatched_count"
    }
    assert matching["matched_count"] + matching["unmatched_count"] == expected["scheme_count"]
    assert matching["total_schemes"] == expected["scheme_count"]
    assert all(
        row["match_method"] == "ISIN" and row["match_status"] == "MATCHED"
        for row in matching["matched"]
    )
    assert all(
        row["match_status"] == "UNMATCHED"
        and row["match_reason"] in {"missing_isin", "isin_not_found", "empty_reference_data"}
        for row in matching["unmatched"]
    )
    switch = result["switch_analysis"]
    assert len(switch["candidates"]) == matching["unmatched_count"]
    assert switch["total_potential_value"] == pytest.approx(
        sum(scheme["valuation"] for scheme in matching["unmatched"])
    )

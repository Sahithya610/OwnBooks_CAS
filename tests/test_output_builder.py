import json
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import app
from app.output.builder import build_cas_response
from app.output.schemas import CASResponseSchema
from app.services.cas_processor import process_cas_pdf
from scripts.make_synthetic_cas import generate_dataset


def _processing_result(*, is_valid=True, match_method="ISIN", match_status="MATCHED"):
    scheme = {
        "amc": "Example AMC",
        "scheme_name": "Example Fund - Direct Growth",
        "scheme_code": "EX001",
        "isin": "INF000EXAMPLE1",
        "folio": "FOL-1",
        "opening_units": Decimal("10.0"),
        "closing_units": Decimal("12.0"),
        "nav": Decimal("10.5"),
        "valuation": Decimal("126.0"),
        "transactions": [],
    }
    matched = []
    unmatched = []
    if match_status == "MATCHED":
        matched = [{
            "cas_scheme": scheme,
            "match_method": match_method,
            "match_confidence": Decimal("100") if match_method != "FUZZY_NAME" else 95.5,
            "match_assumption": match_method == "FUZZY_NAME",
            "match_status": "MATCHED",
            "reference_fund": {
                "scheme_name": "Example Arbitrage Fund",
                "isin": "INF000EXAMPLE1",
                "nav": Decimal("10.25"),
                "nav_date": "2026-12-14",
                "source": "test",
            },
            "nav_comparison": {
                "cas_nav": Decimal("10.5"),
                "reference_nav": Decimal("10.25"),
                "difference": Decimal("0.25"),
            },
        }]
    else:
        unmatched = [{**scheme, "match_status": "UNMATCHED", "match_reason": "ambiguous_scheme_name"}]

    return {
        "filename": "statement.pdf",
        "cas_data": {
            "investor_name": "Do Not Return",
            "pan": "ABCDE1234F",
            "statement_period": {"start": "2026-01-01", "end": "2026-12-15"},
            "schemes": [scheme],
        },
        "errors": [] if is_valid else ["field 'nav' must be numeric"],
        "is_valid": is_valid,
        "matching_result": {"matched": matched, "unmatched": unmatched},
        "transaction_analysis": {
            "investor_name": "Do Not Return",
            "scheme_summaries": [{
                "isin": scheme["isin"],
                "folio": scheme["folio"],
                "scheme_name": scheme["scheme_name"],
                "total_purchase_amount": Decimal("50.00"),
                "current_value": Decimal("126.0"),
                "closing_units": Decimal("12.0"),
                "units_match": True,
            }],
            "total_invested_amount": Decimal("50.00"),
            "total_current_value": Decimal("126.0"),
        } if is_valid else None,
        "switch_analysis": {"candidates": [], "total_potential_value": 0} if is_valid else None,
    }


def test_builder_maps_valid_response_and_serializes_decimals_as_json_numbers():
    response = build_cas_response(
        _processing_result(),
        processing_id="provided-processing-id",
        report_id="provided-report-id",
        processing_date="2026-12-15T10:00:00Z",
        investor_ref="opaque-reference",
    )
    payload = response.model_dump(mode="json")

    assert isinstance(response, CASResponseSchema)
    assert response.status == "COMPLETED"
    assert response.validation_status == "VALID"
    assert response.schemes[0].match.method == "ISIN"
    assert response.schemes[0].comparison.fields[0].difference == 0.25
    assert response.schemes[0].cas.transactions == []
    assert payload["schemes"][0]["cas"]["valuation"] == 126.0
    assert "Do Not Return" not in json.dumps(payload)
    assert "ABCDE1234F" not in json.dumps(payload)


@pytest.mark.parametrize(
    "status",
    [
        "MATCHED", "DIFFERENCE_FOUND", "STALE_REFERENCE", "REFERENCE_NOT_FOUND",
        "DATE_MISMATCH", "SOURCE_CONFLICT", "INVALID_DATA",
    ],
)
def test_builder_maps_structured_nav_comparison_statuses(status):
    raw = _processing_result()
    raw["matching_result"]["matched"][0]["nav_comparison_result"] = {
        "status": status,
        "freshness": "ACCEPTABLE",
        "cas_nav": "10.5",
        "reference_nav": "10.25",
        "cas_date": "2026-12-15",
        "reference_date": "2026-12-14",
        "reference_age_business_days": 1,
        "absolute_difference": "0.25",
        "percentage_difference": "2.439024390243902439024390244",
        "tolerance": "0.01",
        "reason": "review result",
    }

    comparison = build_cas_response(raw).schemes[0].comparison

    assert comparison.status == status
    assert comparison.freshness == "ACCEPTABLE"
    assert comparison.cas_date == "2026-12-15"
    assert comparison.reference_date == "2026-12-14"
    assert comparison.reference_age_business_days == 1
    assert comparison.absolute_difference == 0.25
    assert comparison.percentage_difference == pytest.approx(2.4390243902439024)
    assert comparison.tolerance == 0.01
    assert comparison.reason == "review result"


def test_builder_handles_missing_structured_nav_result_and_serializes_it():
    raw = _processing_result()
    response = build_cas_response(raw)
    payload = response.model_dump(mode="json")

    assert response.schemes[0].comparison.status is None
    assert response.schemes[0].comparison.fields[0].difference == 0.25
    assert json.loads(json.dumps(payload))["schemes"][0]["comparison"]["status"] is None


def test_builder_maps_json_compatible_structured_nav_result():
    raw = _processing_result()
    raw["matching_result"]["matched"][0]["nav_comparison_result"] = {
        "status": "DIFFERENCE_FOUND",
        "freshness": "CURRENT",
        "cas_nav": "10.5",
        "reference_nav": "10.25",
        "cas_date": "2026-12-15",
        "reference_date": "2026-12-15",
        "reference_age_business_days": 0,
        "absolute_difference": "0.25",
        "percentage_difference": "2.439024390243902439024390244",
        "tolerance": "0.01",
        "reason": None,
    }

    payload = build_cas_response(raw).model_dump(mode="json")
    encoded = json.dumps(payload)

    assert '"status": "DIFFERENCE_FOUND"' in encoded
    assert payload["schemes"][0]["comparison"]["reference_date"] == "2026-12-15"


@pytest.mark.parametrize("method", ["SCHEME_CODE", "FUZZY_NAME"])
def test_builder_preserves_supported_match_methods(method):
    response = build_cas_response(_processing_result(match_method=method))
    assert response.schemes[0].match.method == method
    assert response.schemes[0].match.status == "MATCHED"


def test_builder_marks_ambiguous_candidate_without_selecting_a_fund():
    response = build_cas_response(
        _processing_result(match_status="AMBIGUOUS")
    )
    scheme = response.schemes[0]
    assert scheme.match.method == "NONE"
    assert scheme.match.status == "AMBIGUOUS"
    assert scheme.match.reason == "ambiguous_scheme_name"
    assert scheme.arbitrage.matched_fund is None


def test_builder_maps_unmatched_reason_and_missing_optional_fields():
    raw = _processing_result(match_status="UNMATCHED")
    raw["matching_result"]["unmatched"][0]["match_reason"] = "missing_isin"
    raw["cas_data"]["schemes"][0].pop("opening_units")
    raw["cas_data"]["schemes"][0].pop("transactions")

    response = build_cas_response(raw)
    scheme = response.schemes[0]
    assert scheme.match.status == "UNMATCHED"
    assert scheme.match.reason == "missing_isin"
    assert scheme.cas.opening_units is None
    assert scheme.cas.transactions == []


def test_builder_maps_invalid_cas_without_downstream_results():
    raw = _processing_result(is_valid=False)
    raw["cas_data"]["schemes"][0]["nav"] = "not-a-number"
    response = build_cas_response(raw)

    assert response.status == "COMPLETED"
    assert response.validation_status == "INVALID"
    assert response.is_valid is False
    assert response.schemes[0].status == "INVALID"
    assert response.transaction_analysis is None
    assert response.switch_analysis is None
    assert response.errors[0].stage == "validation"
    assert response.schemes[0].cas.closing_nav == "not-a-number"


def test_builder_rejects_non_finite_or_boolean_financial_values():
    raw = _processing_result()
    raw["cas_data"]["schemes"][0]["valuation"] = Decimal("NaN")
    with pytest.raises(ValueError, match="finite number"):
        build_cas_response(raw)

    raw = _processing_result()
    raw["cas_data"]["schemes"][0]["valuation"] = True
    with pytest.raises(ValueError, match="finite number"):
        build_cas_response(raw)


def test_builder_validates_required_response_fields():
    raw = _processing_result()
    raw.pop("filename")
    with pytest.raises(ValidationError):
        build_cas_response(raw)


def test_actual_process_cas_pdf_result_converts_to_standard_response(tmp_path):
    generated = {pdf.stem: (pdf, expected) for pdf, expected in generate_dataset(tmp_path)}
    pdf_path, expected_path = generated["cas_demo"]
    import json as json_module

    expected = json_module.loads(expected_path.read_text(encoding="utf-8"))
    references = [
        {"isin": scheme["isin"], "nav": scheme["nav"]}
        for scheme in expected["schemes"]
    ]
    processing_result = process_cas_pdf(
        pdf_path,
        filename=pdf_path.name,
        reference_data=references,
    )

    response = build_cas_response(processing_result)
    assert response.is_valid is True
    assert len(response.schemes) == expected["scheme_count"]
    assert all(scheme.match.status == "MATCHED" for scheme in response.schemes)
    assert response.schemes[0].cas.valuation == expected["schemes"][0]["valuation"]
    assert response.model_dump(mode="json")["processing_id"] is None


def test_v2_upload_returns_standard_response_and_legacy_route_remains_available(tmp_path):
    generated = {pdf.stem: pdf for pdf, _ in generate_dataset(tmp_path)}
    pdf = generated["cas_demo"]
    with TestClient(app) as client:
        v2 = client.post(
            "/v2/reports/upload",
            files={"file": (pdf.name, pdf.read_bytes(), "application/pdf")},
        )
        legacy = client.post(
            "/reports/upload",
            files={"file": (pdf.name, pdf.read_bytes(), "application/pdf")},
        )

    assert v2.status_code == 200, v2.text
    assert v2.json()["schema_version"] == "2.0"
    assert "cas_data" not in v2.json()
    assert v2.json()["processing_id"] is None
    assert legacy.status_code == 200, legacy.text
    assert "cas_data" in legacy.json()

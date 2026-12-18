from fastapi.testclient import TestClient
import pytest
from reportlab.pdfgen import canvas

from app.extraction.cas_parser import parse_cas_text
from app.extraction.pdf_reader import extract_text_from_pdf
from app.main import app
from scripts.make_synthetic_cas import generate_dataset


def test_valid_empty_cas_preserves_investor_and_statement_period(tmp_path):
    pdf_path, _ = next(
        pair for pair in generate_dataset(tmp_path)
        if pair[0].stem == "cas_empty"
    )

    parsed = parse_cas_text(extract_text_from_pdf(pdf_path))

    assert parsed["investor_name"] == "Avery Example"
    assert parsed["pan"] == "ABCDE1234F"
    assert parsed["statement_period"] == {
        "start": "2026-04-01",
        "end": "2026-06-30",
    }
    assert parsed["schemes"] == []


def test_blank_pdf_is_not_treated_as_an_empty_cas(tmp_path):
    pdf_path = tmp_path / "blank.pdf"
    document = canvas.Canvas(str(pdf_path))
    document.showPage()
    document.save()

    extracted_text = extract_text_from_pdf(pdf_path)
    assert extracted_text == ""

    with pytest.raises(ValueError, match="Blank document"):
        parse_cas_text(extracted_text)

    with TestClient(app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("blank.pdf", pdf_path.read_bytes(), "application/pdf")},
        )
    assert response.status_code == 400
    assert "Could not extract text" in response.json()["detail"]


def test_upload_endpoint_accepts_empty_cas_and_returns_zero_totals(tmp_path):
    pdf_path, _ = next(
        pair for pair in generate_dataset(tmp_path)
        if pair[0].stem == "cas_empty"
    )

    with TestClient(app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("cas_empty.pdf", pdf_path.read_bytes(), "application/pdf")},
        )

    assert response.status_code == 200
    data = response.json()
    assert data["cas_data"]["schemes"] == []
    assert data["is_valid"] is True
    assert data["matching_result"]["total_schemes"] == 0
    assert data["matching_result"]["matched_count"] == 0
    assert data["transaction_analysis"]["scheme_summaries"] == []
    assert data["transaction_analysis"]["total_invested_amount"] == 0
    assert data["transaction_analysis"]["total_current_value"] == 0
    assert data["switch_analysis"] == {"candidates": [], "total_potential_value": 0}

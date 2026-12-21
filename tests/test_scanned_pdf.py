import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from app.extraction.pdf_reader import PDFOCRRequiredError, extract_text_from_pdf
from app.main import app
from scripts.make_synthetic_cas import generate_dataset


def _generated_scanned_pdf(tmp_path):
    generated = generate_dataset(tmp_path)
    return next(pdf for pdf, _ in generated if pdf.stem == "cas_scanned")


def _make_mixed_pdf(path):
    raster = Image.new("RGB", (900, 1200), "white")
    draw = ImageDraw.Draw(raster)
    draw.text((50, 50), "Scanned CAS transaction table", fill="black")

    document = canvas.Canvas(str(path), pagesize=A4)
    document.drawString(50, 780, "Text-based page: synthetic statement details")
    document.showPage()
    document.drawImage(ImageReader(raster), 0, 0, width=A4[0], height=A4[1])
    document.showPage()
    document.save()


def test_scanned_fixture_is_rejected_with_ocr_required(tmp_path):
    scanned_pdf = _generated_scanned_pdf(tmp_path)
    expected_path = scanned_pdf.with_suffix(".expected.json")
    expected = json.loads(expected_path.read_text(encoding="utf-8"))

    assert expected["parser_support"] == "known_unsupported"
    with pytest.raises(PDFOCRRequiredError, match="OCR is required"):
        extract_text_from_pdf(scanned_pdf)


def test_mixed_text_and_scanned_pages_are_rejected(tmp_path):
    mixed_pdf = tmp_path / "mixed.pdf"
    _make_mixed_pdf(mixed_pdf)

    with pytest.raises(PDFOCRRequiredError, match="mixes text and scanned pages"):
        extract_text_from_pdf(mixed_pdf)


def test_upload_endpoint_rejects_scanned_pdf_before_analysis(tmp_path, monkeypatch):
    import app.main as api
    from app.services import cas_processor

    scanned_pdf = _generated_scanned_pdf(tmp_path)

    def financial_stage_must_not_run(*args, **kwargs):
        raise AssertionError("Scanned PDF reached downstream financial processing")

    monkeypatch.setattr(cas_processor, "match_funds", financial_stage_must_not_run)
    monkeypatch.setattr(cas_processor, "analyze_transactions", financial_stage_must_not_run)
    monkeypatch.setattr(cas_processor, "identify_switch_candidates", financial_stage_must_not_run)

    with TestClient(app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("cas_scanned.pdf", scanned_pdf.read_bytes(), "application/pdf")},
        )

    assert response.status_code == 400
    assert "OCR is required" in response.json()["detail"]

import os

import pytest
from fastapi.testclient import TestClient

from app.extraction.pdf_reader import (
    PDFPasswordIncorrectError,
    PDFPasswordRequiredError,
    PDFReadError,
    extract_text_from_pdf,
)
from scripts.make_synthetic_cas import PASSWORD, generate_dataset


def _password_pdf(tmp_path):
    generated = generate_dataset(tmp_path)
    return next(pdf for pdf, _ in generated if pdf.stem == "cas_password_protected")


def test_reader_extracts_password_protected_pdf_with_correct_password(tmp_path):
    pdf_path = _password_pdf(tmp_path)
    text = extract_text_from_pdf(pdf_path, password=PASSWORD)
    assert "Avery Example" in text
    assert "Cedar Large Cap Fund" in text


def test_reader_requires_password_for_encrypted_pdf(tmp_path):
    pdf_path = _password_pdf(tmp_path)
    with pytest.raises(PDFPasswordRequiredError, match="password-protected"):
        extract_text_from_pdf(pdf_path)


def test_reader_rejects_incorrect_password(tmp_path):
    pdf_path = _password_pdf(tmp_path)
    with pytest.raises(PDFPasswordIncorrectError, match="password is incorrect"):
        extract_text_from_pdf(pdf_path, password="wrong-password")


def test_reader_preserves_unencrypted_pdf_processing(tmp_path):
    pdf_path = next(
        pdf for pdf, _ in generate_dataset(tmp_path)
        if pdf.stem == "cas_demo"
    )
    assert "Avery Example" in extract_text_from_pdf(pdf_path)


def test_reader_reports_corrupted_pdf(tmp_path):
    pdf_path = tmp_path / "corrupted.pdf"
    pdf_path.write_bytes(b"not a PDF document")
    with pytest.raises(PDFReadError, match="corrupted or cannot be read"):
        extract_text_from_pdf(pdf_path)


@pytest.mark.parametrize(
    "password, expected_status, expected_detail",
    [
        (PASSWORD, 200, None),
        ("wrong-password", 400, "incorrect"),
        (None, 400, "password-protected"),
    ],
)
def test_upload_endpoint_accepts_optional_password_and_cleans_temp_pdf(
    tmp_path, monkeypatch, password, expected_status, expected_detail
):
    import app.main as api
    from app.services import cas_processor

    pdf_path = _password_pdf(tmp_path)
    pdf_content = pdf_path.read_bytes()
    real_reader = extract_text_from_pdf
    temporary_paths = []

    def recording_reader(path, password=None):
        temporary_paths.append(path)
        return real_reader(path, password=password)

    monkeypatch.setattr(cas_processor, "extract_text_from_pdf", recording_reader)
    monkeypatch.setattr(cas_processor, "match_funds", lambda cas_data: {"matched": []})
    monkeypatch.setattr(cas_processor, "analyze_transactions", lambda cas_data: {"analyzed": True})
    monkeypatch.setattr(cas_processor, "identify_switch_candidates", lambda cas_data, result: [])

    files = {"file": ("protected.pdf", pdf_content, "application/pdf")}
    form_data = {} if password is None else {"password": password}
    with TestClient(api.app) as client:
        response = client.post("/reports/upload", files=files, data=form_data)

    assert response.status_code == expected_status
    if expected_detail:
        assert expected_detail in response.json()["detail"]
    else:
        # Privacy contract since Phase 6D: the legacy v1 payload keeps its
        # shape while raw investor identifiers are redacted to null.
        payload = response.json()["cas_data"]
        assert payload["investor_name"] is None
        assert payload["pan"] is None
        assert "Avery Example" not in response.text
        assert "ABCDE1234F" not in response.text
    assert PASSWORD not in response.text
    assert temporary_paths
    assert all(not os.path.exists(path) for path in temporary_paths)


def test_upload_endpoint_remains_compatible_with_unencrypted_pdfs(tmp_path, monkeypatch):
    import app.main as api
    from app.services import cas_processor

    pdf_path = next(
        pdf for pdf, _ in generate_dataset(tmp_path)
        if pdf.stem == "cas_demo"
    )
    monkeypatch.setattr(cas_processor, "match_funds", lambda cas_data: {"matched": []})
    monkeypatch.setattr(cas_processor, "analyze_transactions", lambda cas_data: {"analyzed": True})
    monkeypatch.setattr(cas_processor, "identify_switch_candidates", lambda cas_data, result: [])

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("cas_demo.pdf", pdf_path.read_bytes(), "application/pdf")},
        )

    assert response.status_code == 200
    # Privacy contract since Phase 6D: raw investor identifiers are nulled in
    # the legacy response while holdings and financial fields stay intact.
    payload = response.json()["cas_data"]
    assert payload["investor_name"] is None
    assert payload["pan"] is None
    assert payload["schemes"]
    for scheme in payload["schemes"]:
        assert scheme["folio"] is None
        assert scheme["closing_units"] is not None
    assert "Avery Example" not in response.text
    assert "ABCDE1234F" not in response.text

import logging
import os

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import app.main as api
from app.upload_security import (
    UploadRequestSizeLimitMiddleware,
    get_max_pdf_upload_size_bytes,
)
from scripts.make_synthetic_cas import generate_dataset


def _valid_pdf(tmp_path):
    return next(pdf for pdf, _ in generate_dataset(tmp_path) if pdf.stem == "cas_demo")


def test_upload_rejects_non_pdf_content_even_with_pdf_name_and_mime(monkeypatch):
    def processing_must_not_run(*args, **kwargs):
        raise AssertionError("Non-PDF content reached processing")

    monkeypatch.setattr(api, "process_cas_pdf", processing_must_not_run)
    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("statement.pdf", b"not a pdf", "application/pdf")},
        )

    assert response.status_code == 400
    assert response.json() == {"detail": "Uploaded file is not a valid PDF"}


def test_upload_rejects_path_traversal_filename(tmp_path, monkeypatch):
    pdf_path = _valid_pdf(tmp_path)
    monkeypatch.setattr(
        api,
        "process_cas_pdf",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("Invalid filename reached processing")
        ),
    )

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={
                "file": ("../../private/statement.pdf", pdf_path.read_bytes(), "application/pdf")
            },
        )

    assert response.status_code == 400
    assert response.json() == {"detail": "A valid PDF filename is required"}


def test_upload_rejects_empty_pdf_without_processing(monkeypatch):
    monkeypatch.setattr(
        api,
        "process_cas_pdf",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("Empty upload reached processing")
        ),
    )
    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("empty.pdf", b"", "application/pdf")},
        )

    assert response.status_code == 400
    assert response.json() == {"detail": "Uploaded file is empty"}


def test_upload_rejects_malformed_pdf_with_sanitized_error(monkeypatch, caplog):
    def fail_with_sensitive_pdf_error(*args, **kwargs):
        from app.extraction.pdf_reader import PDFReadError

        raise PDFReadError("PAN ABCDE1234F amount 765432")

    monkeypatch.setattr(api, "process_cas_pdf", fail_with_sensitive_pdf_error)
    with caplog.at_level(logging.INFO):
        with TestClient(api.app) as client:
            response = client.post(
                "/reports/upload",
                files={"file": ("malformed.pdf", b"%PDF-1.4\nmalformed", "application/pdf")},
            )

    assert response.status_code == 400
    assert response.json() == {"detail": "The PDF is corrupted or cannot be read"}
    assert "ABCDE1234F" not in response.text + caplog.text
    assert "765432" not in response.text + caplog.text


def test_upload_enforces_configured_pdf_size_limit_and_cleans_temp_file(
    tmp_path, monkeypatch
):
    pdf_path = _valid_pdf(tmp_path)
    temp_paths = []

    def should_not_process(pdf_path, **kwargs):
        temp_paths.append(pdf_path)
        raise AssertionError("Oversized upload reached processing")

    monkeypatch.setattr(api, "process_cas_pdf", should_not_process)
    monkeypatch.setattr(api.app.state, "max_pdf_upload_size_bytes", 32)

    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("large.pdf", pdf_path.read_bytes(), "application/pdf")},
        )

    assert response.status_code == 413
    assert response.json() == {
        "detail": "Uploaded PDF exceeds the maximum allowed size"
    }
    assert temp_paths == []


def test_upload_cleans_temp_file_and_sanitizes_unexpected_error(
    tmp_path, monkeypatch
):
    pdf_path = _valid_pdf(tmp_path)
    temp_paths = []

    def fail_after_receiving_file(path, **kwargs):
        temp_paths.append(path)
        raise RuntimeError("PAN ABCDE1234F; investor Avery; amount 987654")

    monkeypatch.setattr(api, "process_cas_pdf", fail_after_receiving_file)
    with TestClient(api.app) as client:
        response = client.post(
            "/reports/upload",
            files={"file": ("statement.pdf", pdf_path.read_bytes(), "text/plain")},
        )

    assert response.status_code == 500
    assert response.json() == {"detail": "CAS processing could not be completed"}
    assert temp_paths and all(not os.path.exists(path) for path in temp_paths)
    assert "ABCDE1234F" not in response.text
    assert "Avery" not in response.text
    assert "987654" not in response.text


def test_upload_parse_errors_do_not_return_or_log_sensitive_values(
    tmp_path, monkeypatch, caplog
):
    pdf_path = _valid_pdf(tmp_path)

    def fail_with_sensitive_detail(*args, **kwargs):
        raise ValueError("PAN ABCDE1234F transaction amount 987654")

    monkeypatch.setattr(api, "process_cas_pdf", fail_with_sensitive_detail)
    with caplog.at_level(logging.INFO):
        with TestClient(api.app) as client:
            response = client.post(
                "/reports/upload",
                files={"file": ("statement.pdf", pdf_path.read_bytes(), "application/pdf")},
            )

    assert response.status_code == 400
    assert response.json() == {"detail": "CAS document is invalid or unsupported"}
    assert "ABCDE1234F" not in response.text + caplog.text
    assert "987654" not in response.text + caplog.text


def test_upload_password_is_not_returned_or_logged(tmp_path, caplog):
    pdf_path = next(
        pdf for pdf, _ in generate_dataset(tmp_path)
        if pdf.stem == "cas_password_protected"
    )
    supplied_password = "distinct-test-password-value"

    with caplog.at_level(logging.INFO):
        with TestClient(api.app) as client:
            response = client.post(
                "/reports/upload",
                files={"file": ("locked.pdf", pdf_path.read_bytes(), "application/pdf")},
                data={"password": supplied_password},
            )

    assert response.status_code == 400
    assert supplied_password not in response.text + caplog.text


def test_upload_body_middleware_rejects_large_requests_before_form_parsing():
    limited_app = FastAPI()

    @limited_app.post("/reports/upload")
    async def receive_body(request: Request):
        return {"size": len(await request.body())}

    limited_app.add_middleware(
        UploadRequestSizeLimitMiddleware,
        max_request_bytes=64,
    )
    with TestClient(limited_app) as client:
        response = client.post("/reports/upload", content=b"x" * 128)

    assert response.status_code == 413
    assert response.json() == {
        "detail": "Upload request exceeds the configured size limit"
    }


def test_max_pdf_size_configuration_is_positive_and_configurable(monkeypatch):
    monkeypatch.setenv("MAX_PDF_UPLOAD_SIZE_BYTES", "123456")
    assert get_max_pdf_upload_size_bytes() == 123456

    monkeypatch.setenv("MAX_PDF_UPLOAD_SIZE_BYTES", "0")
    try:
        get_max_pdf_upload_size_bytes()
    except RuntimeError as error:
        assert str(error) == "MAX_PDF_UPLOAD_SIZE_BYTES must be a positive integer"
    else:
        raise AssertionError("Invalid upload limit was accepted")

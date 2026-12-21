import json

import pytest

from app.extraction.pdf_reader import PDFPasswordRequiredError
from app.services import cas_processor
from scripts.make_synthetic_cas import generate_dataset


def test_process_cas_pdf_runs_pipeline_with_supplied_reference_data(tmp_path):
    generated = {
        pdf.stem: (pdf, expected)
        for pdf, expected in generate_dataset(tmp_path)
    }
    pdf_path, expected_path = generated["cas_demo"]
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    reference_data = [
        {"isin": scheme["isin"], "nav": scheme["nav"]}
        for scheme in expected["schemes"]
    ]

    result = cas_processor.process_cas_pdf(
        pdf_path,
        filename="statement.pdf",
        reference_data=reference_data,
    )

    assert result["filename"] == "statement.pdf"
    assert result["errors"] == []
    assert result["is_valid"] is True
    assert result["matching_result"]["matched_count"] == expected["scheme_count"]
    assert result["transaction_analysis"]["total_current_value"] == pytest.approx(
        sum(scheme["valuation"] for scheme in expected["schemes"])
    )
    assert isinstance(result["switch_analysis"]["candidates"], list)


def test_invalid_cas_skips_all_downstream_processing(tmp_path, monkeypatch):
    generated = {
        pdf.stem: pdf for pdf, _ in generate_dataset(tmp_path)
    }

    def downstream_must_not_run(*args, **kwargs):
        pytest.fail("Invalid CAS data reached downstream processing")

    monkeypatch.setattr(cas_processor, "match_funds", downstream_must_not_run)
    monkeypatch.setattr(cas_processor, "analyze_transactions", downstream_must_not_run)
    monkeypatch.setattr(cas_processor, "identify_switch_candidates", downstream_must_not_run)

    result = cas_processor.process_cas_pdf(
        generated["cas_invalid_values"], filename="invalid.pdf"
    )

    assert result["is_valid"] is False
    assert result["errors"]
    assert result["matching_result"] is None
    assert result["transaction_analysis"] is None
    assert result["switch_analysis"] is None


def test_process_cas_pdf_preserves_password_errors(tmp_path):
    generated = {
        pdf.stem: pdf for pdf, _ in generate_dataset(tmp_path)
    }

    with pytest.raises(PDFPasswordRequiredError):
        cas_processor.process_cas_pdf(
            generated["cas_password_protected"], filename="protected.pdf"
        )

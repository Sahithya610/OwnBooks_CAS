import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.comparison.comparator import ComparisonPolicy, ComparisonStatus
from app.extraction.pdf_reader import PDFPasswordRequiredError
from app.output.builder import build_cas_response
from app.services import cas_processor
from app.db.repositories.arbitrage_fund import ArbitrageReferenceConflictError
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


def _install_minimal_valid_processor_inputs(monkeypatch, statement_end="2026-06-15"):
    scheme = {
        "amc": "Example AMC",
        "scheme_name": "Example Fund",
        "isin": "INF000EXAMPLE1",
        "nav": Decimal("10.40"),
        "transactions": [],
    }
    cas_data = {
        "statement_period": {"start": "2026-01-01", "end": statement_end},
        "schemes": [scheme],
    }
    matched_row = {
        "cas_scheme": scheme,
        "match_method": "ISIN",
        "match_status": "MATCHED",
        "reference_fund": {
            "isin": "INF000EXAMPLE1",
            "nav": Decimal("9.00"),
            "nav_date": "2026-06-10",
            "source": "legacy-reference",
        },
        "nav_comparison": {
            "cas_nav": Decimal("10.40"),
            "reference_nav": Decimal("9.00"),
            "difference": Decimal("1.40"),
        },
    }
    matching_result = {"matched": [matched_row], "unmatched": []}
    monkeypatch.setattr(cas_processor, "extract_text_from_pdf", lambda *a, **k: "cas text")
    monkeypatch.setattr(cas_processor, "parse_cas_text", lambda text: cas_data)
    monkeypatch.setattr(cas_processor, "validate_cas", lambda data: [])
    monkeypatch.setattr(cas_processor, "match_funds", lambda *a, **k: matching_result)
    monkeypatch.setattr(cas_processor, "analyze_transactions", lambda data: {})
    monkeypatch.setattr(
        cas_processor,
        "identify_switch_candidates",
        lambda data, matches: {"candidates": [], "total_potential_value": Decimal("0")},
    )
    return cas_data, matched_row


@pytest.mark.parametrize(
    ("observations", "expected_date", "expected_nav"),
    [
        (
            [(date(2026, 6, 15), Decimal("10.40")),
             (date(2026, 6, 12), Decimal("10.20"))],
            date(2026, 6, 15), Decimal("10.40"),
        ),
        (
            [(date(2026, 6, 14), Decimal("10.30")),
             (date(2026, 6, 12), Decimal("10.20"))],
            date(2026, 6, 14), Decimal("10.30"),
        ),
    ],
)
def test_processor_uses_latest_lookup_observation_on_or_before_statement_date(
    monkeypatch, observations, expected_date, expected_nav
):
    _, matched_row = _install_minimal_valid_processor_inputs(monkeypatch)
    calls = []

    def lookup(isin, statement_date, source):
        calls.append((isin, statement_date, source))
        eligible = [row for row in observations if row[0] <= statement_date]
        if not eligible:
            return None
        nav_date, nav = max(eligible, key=lambda row: row[0])
        return {"isin": isin, "nav": nav, "nav_date": nav_date, "source": source}

    result = cas_processor.process_cas_pdf(
        "unused.pdf",
        "statement.pdf",
        reference_nav_lookup=lookup,
        reference_source="provider-a",
    )

    comparison = result["matching_result"]["matched"][0]
    assert calls == [("INF000EXAMPLE1", date(2026, 6, 15), "provider-a")]
    assert comparison["nav_comparison_result"]["reference_date"] == expected_date.isoformat()
    assert Decimal(comparison["nav_comparison_result"]["reference_nav"]) == expected_nav
    assert comparison["nav_comparison"]["reference_nav"] == expected_nav
    assert comparison["nav_comparison"]["difference"] == Decimal("10.40") - expected_nav
    assert set(comparison["nav_comparison"]) == {"cas_nav", "reference_nav", "difference"}
    assert matched_row["reference_fund"]["nav"] == expected_nav
    assert matched_row["reference_fund"]["nav_date"] == expected_date.isoformat()
    assert matched_row["reference_fund"]["source"] == "provider-a"


def test_response_output_uses_the_same_as_of_observation_as_comparison(monkeypatch):
    _, matched_row = _install_minimal_valid_processor_inputs(monkeypatch)

    result = cas_processor.process_cas_pdf(
        "unused.pdf",
        "statement.pdf",
        reference_nav_lookup=lambda isin, statement_date, source: {
            "isin": isin,
            "nav": Decimal("10.30"),
            "nav_date": date(2026, 6, 13),
            "source": source,
        },
        reference_source="provider-a",
    )
    response = build_cas_response(result)
    scheme = response.schemes[0]

    assert matched_row["reference_fund"]["nav"] == Decimal("10.30")
    assert scheme.arbitrage.nav == 10.30
    assert scheme.arbitrage.nav_date == "2026-06-13"
    assert scheme.arbitrage.source == "provider-a"
    assert scheme.comparison.reference_date == "2026-06-13"
    assert scheme.comparison.fields[0].arbitrage == 10.30


def test_processor_excludes_future_only_reference_nav(monkeypatch):
    _, _ = _install_minimal_valid_processor_inputs(monkeypatch)
    calls = []
    observations = [
        (date(2026, 6, 16), Decimal("10.90")),
    ]

    def lookup(isin, statement_date, source):
        calls.append((isin, statement_date, source))
        eligible = [row for row in observations if row[0] <= statement_date]
        if not eligible:
            return None
        nav_date, nav = max(eligible, key=lambda row: row[0])
        return {"isin": isin, "nav": nav, "nav_date": nav_date, "source": source}

    result = cas_processor.process_cas_pdf(
        "unused.pdf",
        "statement.pdf",
        reference_nav_lookup=lookup,
        reference_source="provider-a",
    )

    matched = result["matching_result"]["matched"][0]
    assert calls == [("INF000EXAMPLE1", date(2026, 6, 15), "provider-a")]
    assert matched["nav_comparison_result"]["status"] == "REFERENCE_NOT_FOUND"
    assert matched["nav_comparison"]["reference_nav"] is None
    assert matched["nav_comparison"]["difference"] is None


@pytest.mark.parametrize("statement_end", [None, "not-a-date"])
def test_processor_marks_missing_or_invalid_statement_date_as_invalid_data(
    monkeypatch, statement_end
):
    _install_minimal_valid_processor_inputs(monkeypatch, statement_end)
    lookup_calls = []

    def lookup(*args):
        lookup_calls.append(args)
        return {"nav": Decimal("10"), "nav_date": date(2026, 6, 14)}

    result = cas_processor.process_cas_pdf(
        "unused.pdf", "statement.pdf", reference_nav_lookup=lookup
    )

    matched = result["matching_result"]["matched"][0]
    assert matched["nav_comparison_result"]["status"] == ComparisonStatus.INVALID_DATA.value
    assert matched["nav_comparison_result"]["reason"] == (
        "CAS statement end date is missing or invalid"
    )
    assert matched["nav_comparison"]["reference_nav"] is None
    assert lookup_calls == []


def test_processor_reports_explicit_source_conflict(monkeypatch):
    _install_minimal_valid_processor_inputs(monkeypatch)

    def lookup(isin, statement_date, source):
        raise cas_processor.ReferenceNAVConflictError("conflicting sources")

    result = cas_processor.process_cas_pdf(
        "unused.pdf",
        "statement.pdf",
        reference_nav_lookup=lookup,
    )

    matched = result["matching_result"]["matched"][0]
    assert matched["nav_comparison_result"]["status"] == ComparisonStatus.SOURCE_CONFLICT.value
    assert matched["nav_comparison"]["reference_nav"] is None
    assert matched["nav_comparison"]["difference"] is None


def test_repository_source_conflict_becomes_structured_source_conflict(monkeypatch):
    _install_minimal_valid_processor_inputs(monkeypatch)

    def lookup(isin, statement_date, source):
        raise ArbitrageReferenceConflictError(
            isin,
            statement_date,
            [SimpleNamespace(source="provider-a"), SimpleNamespace(source="provider-b")],
        )

    result = cas_processor.process_cas_pdf(
        "unused.pdf", "statement.pdf", reference_nav_lookup=lookup
    )

    matched = result["matching_result"]["matched"][0]
    assert matched["nav_comparison_result"]["status"] == (
        ComparisonStatus.SOURCE_CONFLICT.value
    )


def test_lookup_isin_uses_project_normalization_helper(monkeypatch):
    _, matched_row = _install_minimal_valid_processor_inputs(monkeypatch)
    matched_row["reference_fund"]["isin"] = " inf 000example1 "
    received = []

    def lookup(isin, statement_date, source):
        received.append(isin)
        return {"nav": Decimal("10.40"), "nav_date": statement_date}

    cas_processor.process_cas_pdf(
        "unused.pdf", "statement.pdf", reference_nav_lookup=lookup
    )

    assert received == ["INF000EXAMPLE1"]


def test_processor_passes_configured_comparison_policy(monkeypatch):
    _install_minimal_valid_processor_inputs(monkeypatch)
    policy = ComparisonPolicy(
        absolute_tolerance=Decimal("0.50"),
        relative_tolerance=Decimal("0"),
    )

    result = cas_processor.process_cas_pdf(
        "unused.pdf",
        "statement.pdf",
        reference_nav_lookup=lambda isin, statement_date, source: {
            "isin": isin,
            "nav": Decimal("10.00"),
            "nav_date": statement_date,
            "source": source,
        },
        reference_source="provider-a",
        comparison_policy=policy,
    )

    comparison = result["matching_result"]["matched"][0]
    assert comparison["nav_comparison_result"]["status"] == ComparisonStatus.MATCHED.value
    assert Decimal(comparison["nav_comparison_result"]["tolerance"]) == Decimal("0.50")

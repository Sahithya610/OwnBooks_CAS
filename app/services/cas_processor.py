"""Coordinate the PDF-to-analysis CAS processing workflow."""

from app.extraction.cas_parser import parse_cas_text
from app.extraction.cas_validator import validate_cas
from app.extraction.pdf_reader import extract_text_from_pdf
from app.services.fund_matcher import (
    InvalidCASDataError,
    ReferenceDataError,
    match_funds,
)
from app.services.switch_analyzer import identify_switch_candidates
from app.services.transaction_analyzer import analyze_transactions


class EmptyPDFTextError(ValueError):
    """Raised when a readable PDF contains no extractable text."""


class FundMatchingExecutionError(Exception):
    """Raised when matching fails for an unexpected internal reason."""


def process_cas_pdf(
    pdf_path, filename, password=None, reference_data=None, reference_index=None
):
    """Extract and analyze a CAS PDF, returning the upload response payload.

    This function has no FastAPI dependency. Callers own the PDF path lifecycle
    and may provide reference records directly; ``None`` preserves the matcher's
    configured sample-CSV fallback.
    """
    text = extract_text_from_pdf(pdf_path, password=password)
    if not text.strip():
        raise EmptyPDFTextError("Could not extract text from PDF")

    cas_data = parse_cas_text(text)
    errors = validate_cas(cas_data)

    if errors:
        matching_result = None
        transaction_analysis = None
        switch_analysis = None
    else:
        try:
            if reference_index is not None:
                matching_result = match_funds(cas_data, reference_index=reference_index)
            elif reference_data is None:
                matching_result = match_funds(cas_data)
            else:
                matching_result = match_funds(cas_data, reference_data=reference_data)
        except (ReferenceDataError, InvalidCASDataError):
            raise
        except Exception as exc:
            raise FundMatchingExecutionError from exc

        transaction_analysis = analyze_transactions(cas_data)
        switch_analysis = identify_switch_candidates(cas_data, matching_result)

    return {
        "filename": filename,
        "cas_data": cas_data,
        "errors": errors,
        "is_valid": len(errors) == 0,
        "matching_result": matching_result,
        "transaction_analysis": transaction_analysis,
        "switch_analysis": switch_analysis,
    }

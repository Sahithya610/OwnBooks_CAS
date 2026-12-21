"""Verify legacy samples and summarize representative extended PDF fixtures."""

from pathlib import Path

from app.extraction.cas_parser import parse_cas_text
from app.extraction.cas_validator import validate_cas
from app.extraction.pdf_reader import extract_text_from_pdf


REPOSITORY_DIR = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPOSITORY_DIR / "data" / "synthetic_cas"
FIXTURES = ("cas_demo.pdf", "cas_missing_isin.pdf", "cas_duplicate_transaction.pdf")
SAMPLE_DIR = REPOSITORY_DIR / "data" / "sample"
SAMPLE_PDFS = FIXTURES


def main():
    print("Extended synthetic PDF extraction:")
    for filename in FIXTURES:
        pdf_path = FIXTURE_DIR / filename
        try:
            text = extract_text_from_pdf(pdf_path)
            print(f"{filename}: extracted {len(text)} characters")
        except Exception as exc:
            print(f"{filename}: extraction error: {type(exc).__name__}: {exc}")

    print("\nSample CAS validation:")
    for filename in SAMPLE_PDFS:
        print(f"\nPDF: {filename}")
        try:
            text = extract_text_from_pdf(SAMPLE_DIR / filename)
            cas_data = parse_cas_text(text)
            errors = validate_cas(cas_data)
            print(f"Schemes parsed: {len(cas_data.get('schemes', []))}")
            if errors:
                print("Validation errors:")
                for error in errors:
                    print(f"  - {error}")
                print("FAIL")
            else:
                print("Validation errors: none")
                print("PASS")
        except Exception as exc:
            print("FAIL")
            print(f"Processing error: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()

"""Compare concise extraction summaries for representative synthetic PDFs."""

from pathlib import Path

from app.extraction.pdf_reader import extract_text_from_pdf


FIXTURE_DIR = Path(__file__).resolve().parents[1] / "data" / "synthetic_cas"
FIXTURES = ("cas_demo.pdf", "cas_missing_isin.pdf", "cas_duplicate_transaction.pdf")


def main():
    for filename in FIXTURES:
        pdf_path = FIXTURE_DIR / filename
        text = extract_text_from_pdf(pdf_path)
        print(f"{filename}: extracted {len(text)} characters")


if __name__ == "__main__":
    main()

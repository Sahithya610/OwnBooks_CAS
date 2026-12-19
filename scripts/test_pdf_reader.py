"""Small manual PDF extraction check; pytest coverage lives under tests/."""

import argparse
from pathlib import Path

from app.extraction.pdf_reader import extract_text_from_pdf


def main():
    default_pdf = Path(__file__).resolve().parents[1] / "data" / "synthetic_cas" / "cas_demo.pdf"
    argument_parser = argparse.ArgumentParser(description=__doc__)
    argument_parser.add_argument("pdf", nargs="?", type=Path, default=default_pdf)
    args = argument_parser.parse_args()

    extracted_text = extract_text_from_pdf(args.pdf)
    print(f"Extracted {len(extracted_text)} characters from {args.pdf.name}")


if __name__ == "__main__":
    main()

"""Small manual parser check; field-level pytest coverage lives under tests/."""

import argparse
from pathlib import Path

from app.extraction.cas_parser import parse_cas_text
from app.extraction.cas_validator import validate_cas
from app.extraction.pdf_reader import extract_text_from_pdf


def main():
    default_pdf = Path(__file__).resolve().parents[1] / "data" / "synthetic_cas" / "cas_missing_isin.pdf"
    argument_parser = argparse.ArgumentParser(description=__doc__)
    argument_parser.add_argument("pdf", nargs="?", type=Path, default=default_pdf)
    args = argument_parser.parse_args()

    cas_data = parse_cas_text(extract_text_from_pdf(args.pdf))
    error_count = len(validate_cas(cas_data))
    transaction_count = sum(len(scheme["transactions"]) for scheme in cas_data["schemes"])
    print(
        f"Parsed {len(cas_data['schemes'])} schemes and {transaction_count} transactions "
        f"from {args.pdf.name}; validation errors: {error_count}"
    )


if __name__ == "__main__":
    main()

from app.extraction.pdf_reader import extract_text_from_pdf
from app.extraction.cas_parser import parse_cas_text
from app.extraction.cas_validator import validate_cas


text = extract_text_from_pdf("cas_missing_isin.pdf")

cas_data = parse_cas_text(text)
errors = validate_cas(cas_data)

from pprint import pprint
pprint(cas_data)

for error in errors:
    print(error)


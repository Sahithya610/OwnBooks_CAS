import pdfplumber

pdf_files = [
    "cas_demo.pdf",
    "cas_missing_isin.pdf",
    "cas_duplicate_transaction.pdf"
]

for file in pdf_files:
    print(f"\nChecking: {file}")

    with pdfplumber.open(file) as pdf:
        for page in pdf.pages:
            text = page.extract_text()
            print(text)
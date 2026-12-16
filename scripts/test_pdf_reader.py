from app.extraction.pdf_reader import extract_text_from_pdf 

text = extract_text_from_pdf('cas_demo.pdf')

print(text)
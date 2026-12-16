from fastapi import FastAPI, UploadFile, File, HTTPException
import tempfile 
import os 

from app.extraction.pdf_reader import extract_text_from_pdf
from app.extraction.cas_parser import parse_cas_text 
from app.extraction.cas_validator import validate_cas 


app = FastAPI()

@app.post("/reports/upload")
async def upload_cas(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(
            status_code = 400,
            detail="Only PDF files are supported"
        )

    file_content = await file.read()

    temp_path = None 

    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as temp_file:
            temp_file.write(file_content)
            temp_path = temp_file.name 
        text = extract_text_from_pdf(temp_path)
        cas_data = parse_cas_text(text)
        errors = validate_cas(cas_data)

        return {
            "filename": file.filename,
            "cas_data": cas_data,
            "errors": errors,
            "is_valid": len(errors) == 0
        }

    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)
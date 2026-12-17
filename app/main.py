
from fastapi import FastAPI, UploadFile, File, HTTPException
import tempfile
import os

from app.extraction.pdf_reader import extract_text_from_pdf
from app.extraction.cas_parser import parse_cas_text
from app.extraction.cas_validator import validate_cas
from app.services.fund_matcher import match_funds

from app.services.transaction_analyzer import analyze_transactions

app = FastAPI(title="OwnBooks CAS Microservice")


@app.get("/")
def home():
    return {"message": "OwnBooks CAS Microservice is running"}


@app.post("/reports/upload")
async def upload_cas(file: UploadFile = File(...)):

    # 1. Validate file type
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=400,
            detail="Only PDF files are supported"
        )

    file_content = await file.read()

    if not file_content:
        raise HTTPException(
            status_code=400,
            detail="Uploaded file is empty"
        )

    temp_path = None

    try:
        # 2. Save uploaded PDF temporarily
        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=".pdf"
        ) as temp_file:
            temp_file.write(file_content)
            temp_path = temp_file.name

        # 3. Extract text
        text = extract_text_from_pdf(temp_path)

        if not text.strip():
            raise HTTPException(
                status_code=400,
                detail="Could not extract text from PDF"
            )

        # 4. Parse CAS data
        cas_data = parse_cas_text(text)

        # 5. Validate CAS data
        errors = validate_cas(cas_data)

        # 6. Match funds using ISIN
        matching_result = match_funds(cas_data)

        # 7. Transaction analysis
        transaction_analysis = analyze_transactions(cas_data)

        # 8. Return complete response
        return {
            "filename": file.filename,
            "cas_data": cas_data,
            "errors": errors,
            "is_valid": len(errors) == 0,
            "matching_result": matching_result,
            "transaction_analysis": transaction_analysis
        }

    finally:
        # 8. Delete temporary PDF
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


from fastapi import FastAPI, UploadFile, File, Form, HTTPException
import tempfile
import os

from app.extraction.pdf_reader import (
    PDFPasswordIncorrectError,
    PDFPasswordRequiredError,
    PDFReadError,
    extract_text_from_pdf,
)
from app.extraction.cas_parser import parse_cas_text
from app.extraction.cas_validator import validate_cas
from app.services.fund_matcher import (
    InvalidCASDataError,
    ReferenceDataError,
    match_funds,
)

from app.services.transaction_analyzer import analyze_transactions

from app.services.switch_analyzer import identify_switch_candidates

app = FastAPI(title="OwnBooks CAS Microservice")


@app.get("/")
def home():
    return {"message": "OwnBooks CAS Microservice is running"}


@app.post("/reports/upload")
async def upload_cas(file: UploadFile = File(...), password: str | None = Form(default=None)):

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
        try:
            text = extract_text_from_pdf(temp_path, password=password)
        except PDFPasswordRequiredError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PDFPasswordIncorrectError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PDFReadError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if not text.strip():
            raise HTTPException(
                status_code=400,
                detail="Could not extract text from PDF"
            )

        # 4. Parse CAS data
        try:
            cas_data = parse_cas_text(text)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # 5. Validate CAS data
        errors = validate_cas(cas_data)

        # Invalid or incomplete CAS data must not enter downstream analysis.
        if errors:
            matching_result = None
            transaction_analysis = None
            switch_analysis = None
        else:
            # 6. Match funds using ISIN
            try:
                matching_result = match_funds(cas_data)
            except ReferenceDataError as exc:
                raise HTTPException(
                    status_code=503,
                    detail="Fund reference data is unavailable or invalid",
                ) from exc
            except InvalidCASDataError as exc:
                raise HTTPException(
                    status_code=422,
                    detail="CAS data is invalid for fund matching",
                ) from exc
            except Exception as exc:
                raise HTTPException(
                    status_code=500,
                    detail="Fund matching could not be completed",
                ) from exc

            # 7. Transaction analysis
            transaction_analysis = analyze_transactions(cas_data)

            # 8. Identify possible switches
            switch_analysis = identify_switch_candidates(cas_data, matching_result)

        # 9. Return complete response
        return {
            "filename": file.filename,
            "cas_data": cas_data,
            "errors": errors,
            "is_valid": len(errors) == 0,
            "matching_result": matching_result,
            "transaction_analysis": transaction_analysis,
            "switch_analysis": switch_analysis
        }

    finally:
        # 8. Delete temporary PDF
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)

from pdfminer.pdfdocument import PDFPasswordIncorrect

import pdfplumber


class PDFPasswordRequiredError(ValueError):
    """Raised when an encrypted PDF is opened without a password."""


class PDFPasswordIncorrectError(ValueError):
    """Raised when the supplied password cannot decrypt a PDF."""


class PDFReadError(ValueError):
    """Raised when a PDF is corrupted or cannot be read."""


class PDFOCRRequiredError(PDFReadError):
    """Raised when image-based page content cannot be extracted as text."""


def extract_text_from_pdf(pdf_path, password=None):
    """Extract PDF text, decrypting encrypted documents in memory when needed."""
    extracted_text = ""
    text_page_count = 0
    image_only_pages = []

    try:
        with pdfplumber.open(pdf_path, password=password) as pdf:
            for page_number, page in enumerate(pdf.pages, start=1):
                page_text = page.extract_text()
                if page_text:
                    extracted_text += page_text + "\n"
                    text_page_count += 1
                elif page.images:
                    image_only_pages.append(page_number)
        if image_only_pages:
            page_list = ", ".join(map(str, image_only_pages))
            if text_page_count:
                detail = (
                    f"This PDF mixes text and scanned pages; page(s) {page_list} "
                    "contain images without extractable text. OCR is required to "
                    "avoid incomplete CAS data"
                )
            else:
                detail = (
                    f"This PDF contains image-based page(s) {page_list} without "
                    "extractable text. OCR is required"
                )
            raise PDFOCRRequiredError(detail)
    except PDFOCRRequiredError:
        raise
    except Exception as exc:
        pending = [exc]
        visited = set()
        while pending:
            cause = pending.pop()
            if cause is None or id(cause) in visited:
                continue
            visited.add(id(cause))
            if isinstance(cause, PDFPasswordIncorrect):
                if password is None or password == "":
                    raise PDFPasswordRequiredError(
                        "This PDF is password-protected; provide its password"
                    ) from exc
                raise PDFPasswordIncorrectError(
                    "The PDF password is incorrect"
                ) from exc
            pending.extend((cause.__cause__, cause.__context__))

        # pdfplumber/pdfminer decrypt while reading; no decrypted temporary file
        # is created. The context manager closes the reader on success or error.
        raise PDFReadError("The PDF is corrupted or cannot be read") from exc

    return extracted_text

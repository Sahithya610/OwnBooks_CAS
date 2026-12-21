"""Upload limits and filename validation for CAS PDF inputs."""

import json
import os
import re


DEFAULT_MAX_PDF_UPLOAD_SIZE_BYTES = 10 * 1024 * 1024
MULTIPART_OVERHEAD_ALLOWANCE_BYTES = 64 * 1024
UPLOAD_READ_CHUNK_BYTES = 64 * 1024
PDF_HEADER_PATTERN = re.compile(rb"%PDF-\d\.\d")


def get_max_pdf_upload_size_bytes():
    configured = os.getenv("MAX_PDF_UPLOAD_SIZE_BYTES")
    if configured is None:
        return DEFAULT_MAX_PDF_UPLOAD_SIZE_BYTES
    try:
        limit = int(configured)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("MAX_PDF_UPLOAD_SIZE_BYTES must be a positive integer") from exc
    if limit <= 0:
        raise RuntimeError("MAX_PDF_UPLOAD_SIZE_BYTES must be a positive integer")
    return limit


def sanitize_pdf_filename(filename):
    """Return a basename-only PDF filename, rejecting controls and bad suffixes."""
    if not isinstance(filename, str) or not filename:
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in filename):
        return None
    if "/" in filename or "\\" in filename:
        return None

    basename = filename.strip()
    if (
        not basename
        or basename in {".", ".."}
        or len(basename) > 255
        or not basename.lower().endswith(".pdf")
    ):
        return None
    return basename


def has_pdf_header(prefix):
    """Check the PDF version marker in the format's first 1024 bytes."""
    return bool(PDF_HEADER_PATTERN.search(prefix[:1024]))


class RequestBodyTooLarge(Exception):
    """Internal signal used to stop oversized multipart uploads."""


class PDFUploadTooLargeError(ValueError):
    """Raised when an input PDF exceeds the configured byte limit."""


class UploadRequestSizeLimitMiddleware:
    """Bound total upload request bytes before multipart parsing begins."""

    def __init__(
        self,
        app,
        *,
        max_request_bytes,
        upload_path="/reports/upload",
    ):
        self.app = app
        self.max_request_bytes = int(max_request_bytes)
        self.upload_path = upload_path

    @staticmethod
    async def _reject(send):
        body = json.dumps({"detail": "Upload request exceeds the configured size limit"}).encode()
        await send({
            "type": "http.response.start",
            "status": 413,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if (
            scope.get("type") != "http"
            or scope.get("method") != "POST"
            or scope.get("path") != self.upload_path
        ):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except ValueError:
                declared_length = None
            if declared_length is not None and declared_length > self.max_request_bytes:
                await self._reject(send)
                return

        received_bytes = 0

        async def limited_receive():
            nonlocal received_bytes
            message = await receive()
            if message.get("type") == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > self.max_request_bytes:
                    raise RequestBodyTooLarge
            return message

        try:
            await self.app(scope, limited_receive, send)
        except RequestBodyTooLarge:
            await self._reject(send)

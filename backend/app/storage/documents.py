"""Bounded document upload and text-extraction helpers."""

from __future__ import annotations

import io
import logging
import os
import subprocess
import threading
import uuid
from pathlib import Path

import pypdf
from fastapi import HTTPException, UploadFile

logger = logging.getLogger(__name__)

MAX_RESUME_PAGES = 12
# OCR is the heaviest CPU work in the app. A few at a time keeps it from
# starving every other request when many scanned resumes arrive together;
# the rest wait their turn in their own worker threads.
OCR_MAX_CONCURRENCY = max(1, int(os.environ.get("OCR_MAX_CONCURRENCY", "2")))
_ocr_slots = threading.BoundedSemaphore(OCR_MAX_CONCURRENCY)
MAX_UPLOAD_READ_CHUNK = 1024 * 1024
CERTIFICATE_EXTENSIONS = (".pdf", ".doc", ".docx", ".png", ".jpg", ".jpeg")
REPLACEMENT_EXTENSIONS = (".pdf", ".doc", ".docx")
REPLACEMENT_MIME_TYPES = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
MAX_CERTIFICATE_BYTES = 5 * 1024 * 1024


def validate_replacement_upload(
    filename: str, content_type: str | None, file_bytes: bytes
) -> str:
    """Validate a replacement by extension, declared MIME, and file signature."""
    extension = Path(filename or "").suffix.lower()
    expected_mime = REPLACEMENT_MIME_TYPES.get(extension)
    if (
        not expected_mime
        or (content_type or "").split(";", 1)[0].strip().lower() != expected_mime
    ):
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type. Please upload a PDF, DOC, or DOCX file.",
        )
    signatures = {
        ".pdf": file_bytes.startswith(b"%PDF"),
        ".doc": file_bytes.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),
        ".docx": file_bytes.startswith(b"PK\x03\x04"),
    }
    if not signatures[extension]:
        raise HTTPException(
            status_code=400,
            detail="Uploaded file content does not match its declared type.",
        )
    return extension


def store_certificate_file(
    docs_dir: Path, candidate_id: str, filename: str, file_bytes: bytes
) -> Path:
    """Persist one certificate file and return its candidate-owned path."""
    dest_dir = docs_dir / candidate_id / "certificates"
    dest_dir.mkdir(parents=True, exist_ok=True)
    ext = Path(filename or "cert").suffix
    dest_path = dest_dir / f"{uuid.uuid4()}{ext}"
    dest_path.write_bytes(file_bytes)
    return dest_path


def extract_pdf_text(file_bytes: bytes) -> tuple[str, bool]:
    """Extract text from PDF; fall back to OCR if text layer is thin."""
    reader = pypdf.PdfReader(io.BytesIO(file_bytes))
    page_count = len(reader.pages)
    logger.info(
        "[resume] pdf_inspected bytes=%d pages=%d",
        len(file_bytes),
        page_count,
    )
    if page_count > MAX_RESUME_PAGES:
        raise HTTPException(status_code=413, detail="Resume has too many pages.")
    text = "\n".join((page.extract_text() or "") for page in reader.pages).strip()
    if len(text) >= 100:
        logger.info("[resume] pdf_extracted chars=%d ocr_used=false", len(text))
        return text, False
    try:
        import pytesseract
        from pdf2image import convert_from_bytes

        with _ocr_slots:
            images = convert_from_bytes(file_bytes, dpi=200)
            text = "\n".join(pytesseract.image_to_string(img) for img in images).strip()
        logger.info("[resume] pdf_extracted chars=%d ocr_used=true", len(text))
        return text, True
    except Exception as exc:
        logger.warning("OCR fallback failed: %s", exc)
        logger.info("[resume] pdf_extracted chars=%d ocr_used=false", len(text))
        return text, False


def extract_word_text(file_bytes: bytes, extension: str) -> str:
    """Extract text from a Microsoft Word document for the normal resume flow."""
    if extension == ".docx":
        from docx import Document

        document = Document(io.BytesIO(file_bytes))
        parts = [paragraph.text for paragraph in document.paragraphs]
        for table in document.tables:
            parts.extend(cell.text for row in table.rows for cell in row.cells)
        return "\n".join(parts).strip()

    # Legacy .doc files require a binary Word reader. antiword is the small,
    # standard system utility used by the backend image for this format.
    result = subprocess.run(
        ["antiword", "-"],
        input=file_bytes,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        raise ValueError("Unable to read the Word document")
    return result.stdout.decode("utf-8", errors="replace").strip()


async def read_upload_limited(file: UploadFile, max_bytes: int) -> bytes:
    """Read an upload in bounded chunks and reject oversized content early."""
    chunks = []
    total = 0
    while True:
        used_unbounded_compat_read = False
        try:
            chunk = await file.read(min(MAX_UPLOAD_READ_CHUNK, max_bytes - total + 1))
        except TypeError:
            # Small unit-test fakes and older UploadFile-compatible wrappers
            # may expose only read(). The production Starlette UploadFile
            # supports bounded reads.
            chunk = await file.read()
            used_unbounded_compat_read = True
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail="Uploaded file is too large.")
        chunks.append(chunk)
        if used_unbounded_compat_read:
            break
    return b"".join(chunks)

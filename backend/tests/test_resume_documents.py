"""Regression coverage for bounded, multi-page resume extraction."""

import io

from pypdf import PdfReader
from reportlab.pdfgen import canvas
import pytest
from fastapi import HTTPException

from app.storage.documents import extract_pdf_text, validate_replacement_upload


def _pdf(page_count: int, text: str = "Jane Doe Resume content") -> bytes:
    output = io.BytesIO()
    document = canvas.Canvas(output)
    for page in range(page_count):
        document.drawString(50, 750, f"{text} page {page + 1}")
        document.showPage()
    document.save()
    return output.getvalue()


def test_five_page_text_pdf_extracts_all_pages_without_page_count_failure():
    content = _pdf(5)

    extracted, used_ocr = extract_pdf_text(content)

    assert len(PdfReader(io.BytesIO(content)).pages) == 5
    assert used_ocr is False
    assert "page 1" in extracted
    assert "page 5" in extracted


def test_large_extracted_text_is_not_truncated_by_pdf_extractor():
    content = _pdf(5, "x" * 4000)

    extracted, _ = extract_pdf_text(content)

    assert len(extracted) > 12000


@pytest.mark.parametrize(
    ("filename", "mime", "signature"),
    [
        ("resume.pdf", "application/pdf", b"%PDF-1.7"),
        ("resume.doc", "application/msword", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),
        (
            "resume.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            b"PK\x03\x04",
        ),
    ],
)
def test_replacement_formats_validate_by_mime_and_signature(filename, mime, signature):
    assert validate_replacement_upload(filename, mime, signature) == "." + filename.rsplit(".", 1)[1]


def test_replacement_rejects_mismatched_mime_or_signature():
    with pytest.raises(HTTPException):
        validate_replacement_upload("resume.docx", "application/pdf", b"PK\x03\x04")
    with pytest.raises(HTTPException):
        validate_replacement_upload("resume.pdf", "application/pdf", b"not-a-pdf")

"""Safe append-only PDF resume editor.

This module never draws over or rewrites existing page content. It validates
approved changes, generates a continuation page, and appends that page to a
copy of the latest PDF artifact.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer

from .pdf_extractor import PdfExtractionError, extract_pdf
from .pdf_layout_analyzer import analyze_pdf
from .pdf_section_mapper import map_sections


class PdfEditError(ValueError):
    """The PDF or approved changes are unsafe for continuation editing."""


SUPPORTED_SECTIONS = {
    "summary",
    "skills",
    "work_experience",
    "projects",
    "education",
    "certifications",
    "document",
}
SUPPORTED_ACTIONS = {
    "add_entry",
    "update_entry",
    "add_detail",
    "add_skill",
    "replace_text",
}
# A rewrite lands here only when it could not be made in the original pages.
REWRITE_TITLE = "Updated wording"
SECTION_TITLES = {
    "summary": "Professional Summary",
    "skills": "Skills",
    "work_experience": "Work Experience",
    "projects": "Projects",
    "education": "Education",
    "certifications": "Certifications",
    "document": REWRITE_TITLE,
}


def _validate_changes(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    valid = []
    seen: set[str] = set()
    for change in changes:
        if not isinstance(change, dict):
            raise PdfEditError("Each PDF document change must be an object.")
        change_id = str(change.get("change_id") or "").strip()
        try:
            uuid.UUID(change_id)
        except (ValueError, AttributeError):
            raise PdfEditError("Each PDF document change requires a valid change_id.") from None
        if change_id in seen:
            raise PdfEditError("Duplicate change_id in the same PDF save request.")
        seen.add(change_id)
        if change.get("requires_approval") is not True:
            raise PdfEditError("Only approved PDF document changes can be applied.")
        if change.get("section") not in SUPPORTED_SECTIONS or change.get("action") not in SUPPORTED_ACTIONS:
            raise PdfEditError("Unsupported PDF document change section or action.")
        content = str(change.get("content") or "").strip()
        if not content or not str(change.get("candidate_evidence") or "").strip():
            raise PdfEditError("PDF document changes require content and candidate evidence.")
        valid.append({**change, "content": content})
    return valid


def _build_continuation(changes: list[dict[str, Any]], destination: Path) -> None:
    styles = getSampleStyleSheet()
    title = ParagraphStyle("ContinuationTitle", parent=styles["Heading1"], fontName="Helvetica-Bold", fontSize=16, leading=20, spaceAfter=16)
    heading = ParagraphStyle("ContinuationHeading", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=11, leading=14, spaceBefore=10, spaceAfter=5)
    body = ParagraphStyle("ContinuationBody", parent=styles["BodyText"], fontName="Helvetica", fontSize=10, leading=14, leftIndent=14, firstLineIndent=-8, spaceAfter=4)
    story: list[Any] = [Paragraph("Resume Continuation", title), Paragraph("Additional confirmed information", styles["BodyText"]), Spacer(1, 12)]
    grouped: dict[str, list[str]] = {}
    for change in changes:
        rewrite = change.get("action") == "replace_text"
        key = "document" if rewrite else change["section"]
        grouped.setdefault(key, []).append(change["content"])
    for section, contents in grouped.items():
        if not contents:
            continue
        story.append(Paragraph(SECTION_TITLES[section], heading))
        for content in contents:
            safe = content.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            story.append(Paragraph(f"• {safe}", body))
    doc = SimpleDocTemplate(str(destination), pagesize=letter, leftMargin=.72 * inch, rightMargin=.72 * inch, topMargin=.72 * inch, bottomMargin=.72 * inch)
    doc.build(story)


def apply_continuation_page(source: Path, destination: Path, changes: list[dict[str, Any]], *, applied_ids: set[str] | None = None) -> tuple[Path, list[str]]:
    """Append approved changes to a copy of ``source`` and return new IDs."""
    if source.suffix.casefold() != ".pdf" or not source.is_file():
        raise PdfEditError("A readable PDF source is required.")
    try:
        extracted = extract_pdf(source.read_bytes())
        analysis = analyze_pdf(extracted)
        map_sections(extracted, analysis)
        reader = PdfReader(str(source))
        if reader.is_encrypted:
            raise PdfEditError("Encrypted PDFs are not supported.")
    except PdfExtractionError as exc:
        raise PdfEditError(str(exc)) from exc
    valid = _validate_changes(changes)
    applied = applied_ids or set()
    pending = [change for change in valid if change["change_id"] not in applied]
    if not pending:
        raise PdfEditError("No new PDF document changes are available.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="eve-pdf-edit-") as temp_dir:
        continuation = Path(temp_dir) / "continuation.pdf"
        _build_continuation(pending, continuation)
        continuation_reader = PdfReader(str(continuation))
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        for page in continuation_reader.pages:
            writer.add_page(page)
        temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
        with temporary.open("wb") as handle:
            writer.write(handle)
        if temporary.stat().st_size < 16 or temporary.read_bytes()[:4] != b"%PDF":
            temporary.unlink(missing_ok=True)
            raise PdfEditError("Generated PDF artifact is invalid.")
        os.replace(temporary, destination)
    return destination, [change["change_id"] for change in pending]

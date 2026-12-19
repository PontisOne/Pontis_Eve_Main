"""Page images and line geometry for the Fix My Resume live resume view."""

from __future__ import annotations

import base64
import re
from typing import Any

import fitz

from .pdf_inplace_editor import BULLET_CHARS, Highlight

MAX_PREVIEW_PAGES = 8
PREVIEW_DPI = 110


def _line_text(line: dict[str, Any]) -> str:
    return "".join(span.get("text", "") for span in line.get("spans", [])).strip()


def _editable_text(text: str) -> str:
    """Line text without a leading bullet, as a rewrite would quote it."""
    stripped = text.lstrip()
    if stripped and stripped[0] in BULLET_CHARS:
        stripped = stripped[1:]
    return re.sub(r"\s+", " ", stripped).strip()


def _search_highlights(
    doc: fitz.Document, changes: list[dict[str, Any]], skip: set[str]
) -> list[Highlight]:
    """Locate change text by search (continuation pages, DOCX renders)."""
    found: list[Highlight] = []
    for change in changes:
        change_id = str(change.get("change_id") or "")
        if not change_id or change_id in skip:
            continue
        words = str(change.get("content") or "").split()
        if not words:
            continue
        # Search a short leading phrase: long text wraps across lines.
        needle = " ".join(words[: min(len(words), 6)])
        for index in range(len(doc) - 1, -1, -1):
            rects = doc[index].search_for(needle)
            if rects:
                rect = rects[-1]
                found.append(
                    (index, (rect.x0 - 1, rect.y0, rect.x1 + 1, rect.y1), change_id)
                )
                break
    return found


def render_pages(
    pdf: bytes,
    *,
    highlights: list[Highlight] | None = None,
    changes: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """PNG pages plus clickable lines and change highlights in PDF points."""
    doc = fitz.open(stream=pdf, filetype="pdf")
    try:
        from .resume_map import page_boxes

        parts = page_boxes(pdf)
    except Exception:  # noqa: BLE001 - boxes are optional; line editing still works
        parts = {}
    marks = list(highlights or [])
    located = {change_id for _page, _rect, change_id in marks}
    marks += _search_highlights(doc, changes or [], located)
    pages: list[dict[str, Any]] = []
    for index, page in enumerate(doc):
        if index >= MAX_PREVIEW_PAGES:
            break
        pixmap = page.get_pixmap(dpi=PREVIEW_DPI, alpha=False)
        lines = []
        for block in page.get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
                text = _line_text(line)
                editable = _editable_text(text)
                if len(editable) < 2:
                    continue
                lines.append(
                    {"bbox": [round(v, 2) for v in line["bbox"]], "text": editable}
                )
        pages.append(
            {
                "width": round(page.rect.width, 2),
                "height": round(page.rect.height, 2),
                "image": "data:image/png;base64,"
                + base64.b64encode(pixmap.tobytes("png")).decode("ascii"),
                "lines": lines,
                "parts": parts.get(index, []),
                "highlights": [
                    {"bbox": [round(v, 2) for v in rect], "change_id": change_id}
                    for page_index, rect, change_id in marks
                    if page_index == index
                ],
            }
        )
    return pages


__all__ = ["MAX_PREVIEW_PAGES", "render_pages"]

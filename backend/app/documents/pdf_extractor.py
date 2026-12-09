"""Read-only PDF extraction primitives for layout-aware resume analysis."""

from __future__ import annotations

import io
from typing import Any

import fitz


class PdfExtractionError(ValueError):
    """The PDF is malformed, encrypted, or otherwise unavailable for analysis."""


def _color(value: int) -> tuple[int, int, int] | None:
    if not value:
        return None
    return ((value >> 16) & 255, (value >> 8) & 255, value & 255)


def _flags(flags: int) -> dict[str, bool]:
    return {"superscript": bool(flags & 1), "italic": bool(flags & 2), "serif": bool(flags & 4), "monospace": bool(flags & 8), "bold": bool(flags & 16)}


def extract_pdf(file_bytes: bytes) -> dict[str, Any]:
    """Extract pages, words, lines, spans, and conservative PDF diagnostics."""
    if not file_bytes:
        raise PdfExtractionError("PDF is empty.")
    try:
        document = fitz.open(stream=io.BytesIO(file_bytes), filetype="pdf")
    except Exception as exc:
        raise PdfExtractionError("PDF is malformed or unreadable.") from exc
    try:
        if document.needs_pass:
            raise PdfExtractionError("Encrypted PDFs are not supported without a password.")
        pages: list[dict[str, Any]] = []
        total_chars = 0
        total_images = 0
        for page_index in range(document.page_count):
            page = document.load_page(page_index)
            words = []
            for item in page.get_text("words"):
                x0, y0, x1, y1, text, block, line, word = item[:8]
                if text.strip():
                    words.append({"text": text, "bbox": [x0, y0, x1, y1], "block": block, "line": line, "word": word})
            blocks: list[dict[str, Any]] = []
            raw = page.get_text("dict")
            for block_index, block in enumerate(raw.get("blocks") or []):
                if block.get("type") == 1:
                    total_images += 1
                    continue
                lines = []
                for line in block.get("lines") or []:
                    spans = []
                    for span in line.get("spans") or []:
                        text = span.get("text") or ""
                        total_chars += len(text.strip())
                        spans.append({"text": text, "bbox": list(span.get("bbox") or []), "font": span.get("font"), "size": span.get("size"), "color": _color(span.get("color", 0)), "flags": _flags(span.get("flags", 0))})
                    if spans:
                        lines.append({"bbox": list(line.get("bbox") or []), "text": "".join(s["text"] for s in spans), "spans": spans})
                if lines:
                    blocks.append({"bbox": list(block.get("bbox") or []), "lines": lines, "text": "\n".join(line["text"] for line in lines), "block": block_index})
            rect = page.rect
            pages.append({"page": page_index + 1, "width": rect.width, "height": rect.height, "rotation": page.rotation, "words": words, "blocks": blocks, "text": page.get_text("text")})
        return {"page_count": document.page_count, "pages": pages, "text_layer_available": total_chars >= 20, "scanned_or_image_only": total_chars < 20 and total_images > 0, "encrypted": False}
    finally:
        document.close()

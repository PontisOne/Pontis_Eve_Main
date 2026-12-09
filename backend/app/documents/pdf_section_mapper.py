"""Section and entry mapping over extracted PDF layout data."""

from __future__ import annotations

from typing import Any

from .section_mapper import normalize_heading, section_for_heading


def map_sections(extracted: dict[str, Any], analysis: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    for page in analysis.get("pages") or []:
        for heading in page.get("headings") or []:
            result.append({"section": heading["section"], "page": page["page"], "heading": normalize_heading(heading["text"]), "bbox": heading["bbox"], "confidence": heading["confidence"]})
    return result


def find_entry(extracted: dict[str, Any], section: str, identifier: str) -> list[dict[str, Any]]:
    needle = normalize_heading(identifier)
    matches = []
    for page in extracted.get("pages") or []:
        for block in page.get("blocks") or []:
            if any(section_for_heading(line.get("text", "")) == section for line in block.get("lines") or []):
                continue
            if needle and needle in normalize_heading(block.get("text", "")):
                matches.append({"page": page["page"], "bbox": block["bbox"], "text": block["text"], "confidence": 0.8})
    return matches

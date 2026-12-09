"""Confidence-scored, read-only PDF layout analysis."""

from __future__ import annotations

from typing import Any

from .section_mapper import section_for_heading


def _overlap(a: list[float], b: list[float]) -> bool:
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


def analyze_pdf(extracted: dict[str, Any]) -> dict[str, Any]:
    pages = []
    for source in extracted.get("pages") or []:
        words = source.get("words") or []
        lines = [line for block in source.get("blocks") or [] for line in block.get("lines") or []]
        headings = []
        for line in lines:
            section = section_for_heading(line.get("text", ""))
            if section:
                headings.append({"section": section, "text": line["text"].strip(), "bbox": line["bbox"], "confidence": 0.95})
        x_centers = sorted({round((word["bbox"][0] + word["bbox"][2]) / 2, 1) for word in words})
        width = float(source.get("width") or 1)
        left = sum(1 for x in x_centers if x < width * 0.4)
        right = sum(1 for x in x_centers if x > width * 0.5)
        columns = 2 if left >= 2 and right >= 1 else 1
        line_bboxes = [line["bbox"] for line in lines if len(line.get("bbox") or []) == 4]
        whitespace = []
        previous_bottom = 0.0
        for bbox in sorted(line_bboxes, key=lambda box: (box[1], box[0])):
            if bbox[1] - previous_bottom >= 18:
                whitespace.append({"bbox": [0, previous_bottom, width, bbox[1]], "height": bbox[1] - previous_bottom})
            previous_bottom = max(previous_bottom, bbox[3])
        height = float(source.get("height") or 1)
        if height - previous_bottom >= 18:
            whitespace.append({"bbox": [0, previous_bottom, width, height], "height": height - previous_bottom})
        pages.append({"page": source.get("page"), "columns": columns, "reading_order_confidence": 0.9 if columns == 1 else 0.65, "headings": headings, "whitespace_regions": whitespace, "overlap_risk": columns > 1 or not bool(lines), "safe_insertion_capacity": round(sum(region["height"] for region in whitespace if region["height"] >= 24), 2)})
    return {"page_count": len(pages), "pages": pages, "layout_confidence": round(sum(page["reading_order_confidence"] for page in pages) / len(pages), 3) if pages else 0.0}

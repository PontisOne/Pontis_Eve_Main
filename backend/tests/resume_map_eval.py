"""Score the resume map against the corpus' true labels.

python -m tests.resume_map_eval        (from backend/) prints every miss
"""

from __future__ import annotations

import sys

import fitz

from app.documents.pdf_inplace_editor import _Composer
from app.documents.resume_map import Part, _Mapper
from tests.resume_corpus import DOCX_SAMPLES, PDF_SAMPLES, Sample, Truth


def _labels(parts: list[Part]) -> dict[int, list[tuple[int, int, str, int]]]:
    """line id -> [(start, end, label, priority)] for every mapped span."""
    spans: dict[int, list[tuple[int, int, str, int]]] = {}

    def add(part: Part, label: str, priority: int) -> None:
        for line_id, start, end in part.spans:
            spans.setdefault(line_id, []).append((start, end, label, priority))

    for part in parts:
        if part.kind == "header":
            for child in part.children:
                add(child, child.kind, 2)
            continue
        section = str(part.section)
        add(part, f"heading:{section}", 2)
        entry_n = item_n = 0
        for child in part.children:
            if child.kind == "skill":
                add(child, "skill", 2)
            elif child.kind == "skill_group":
                add(child, "group", 2)
            elif child.kind == "entry":
                add(child, f"entry:{section}:{entry_n}", 0)
                bullet_n = 0
                for grand in child.children:
                    if grand.kind == "field":
                        add(grand, f"entry:{section}:{entry_n}", 1)
                    elif grand.kind == "bullet":
                        add(grand, f"bullet:{section}:{entry_n}:{bullet_n}", 2)
                        bullet_n += 1
                    elif grand.kind == "text":
                        add(grand, f"body:{section}:{entry_n}", 2)
                entry_n += 1
            elif child.kind == "text":
                add(child, f"text:{section}", 2)
            elif child.kind == "item":
                add(child, f"item:{section}:{item_n}", 2)
                item_n += 1
    return spans


def evaluate(sample: Sample) -> tuple[int, list[str]]:
    composer = _Composer(sample.data, fitz.open(stream=sample.data, filetype="pdf"), {})
    mapper = _Mapper(composer, sample.hints)
    parts = mapper.build()
    spans = _labels(parts)
    misses: list[str] = []
    for truth in sample.truth:
        got = _got(truth, mapper, spans)
        if got != truth.label:
            misses.append(f"{truth.text[:45]!r}: want {truth.label}, got {got}")
    return len(sample.truth), misses


def _got(truth: Truth, mapper: _Mapper, spans) -> str:
    lines = [
        ln
        for ln in mapper.model.lines
        if ln.page == truth.page
        and abs(ln.baseline - truth.baseline) < 2.5
        and truth.text in ln.text
    ]
    if not lines:
        return "<not read>"
    line = min(lines, key=lambda ln: abs(ln.x0 - truth.x))
    start = line.text.find(truth.text)
    end = start + len(truth.text)
    best, best_key = "<unmapped>", (-1, -1)
    for a, b, label, priority in spans.get(line.id, []):
        overlap = min(b, end) - max(a, start)
        if overlap > 0 and (priority, overlap) > best_key:
            best, best_key = label, (priority, overlap)
    return best


def main() -> int:
    total = wrong = 0
    for build in [*PDF_SAMPLES, *DOCX_SAMPLES]:
        sample = build()
        count, misses = (
            evaluate(sample) if build in PDF_SAMPLES else evaluate_docx(sample)
        )
        total += count
        wrong += len(misses)
        print(f"{sample.name:24} {count - len(misses):3}/{count:<3}")
        for miss in misses:
            print(f"    {miss}")
    print(f"{'ALL':24} {total - wrong}/{total} ({100 * (total - wrong) / total:.1f}%)")
    return 0 if wrong == 0 else 1


def evaluate_docx(sample) -> tuple[int, list[str]]:
    import io as _io

    from docx import Document

    from app.documents.docx_map import DocxMapper

    mapper = DocxMapper(Document(_io.BytesIO(sample.data)), sample.hints)
    spans = _labels(mapper.build())
    misses: list[str] = []
    position = 0
    for text, label in sample.truth:
        got = "<not read>"
        for index in range(position, len(mapper.order)):
            para = mapper.order[index]
            start = para.text.find(text)
            if start < 0:
                continue
            position = index
            end, best, best_key = start + len(text), "<unmapped>", (-1, -1)
            for a, b, span_label, priority in spans.get(para.key, []):
                overlap = min(b, end) - max(a, start)
                if overlap > 0 and (priority, overlap) > best_key:
                    best, best_key = span_label, (priority, overlap)
            got = best
            break
        if got != label:
            misses.append(f"{text[:45]!r}: want {label}, got {got}")
    return len(sample.truth), misses


if __name__ == "__main__":
    sys.exit(main())

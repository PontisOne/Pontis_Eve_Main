"""The resume map puts every part of many resume layouts in its true place."""

import io

import pytest
from docx import Document

from app.documents.docx_map import build_docx_map
from app.documents.resume_map import build_pdf_map, iter_parts
from tests.resume_corpus import (
    DOCX_SAMPLES,
    PDF_SAMPLES,
    modern_two_column,
    scanned_image_only,
)
from tests.resume_map_eval import evaluate, evaluate_docx


@pytest.mark.parametrize("build", PDF_SAMPLES, ids=lambda build: build.__name__)
def test_every_pdf_part_is_where_it_belongs(build):
    count, misses = evaluate(build())
    assert misses == [], f"{len(misses)} of {count} misplaced"


@pytest.mark.parametrize("build", DOCX_SAMPLES, ids=lambda build: build.__name__)
def test_every_docx_part_is_where_it_belongs(build):
    count, misses = evaluate_docx(build())
    assert misses == [], f"{len(misses)} of {count} misplaced"


def test_a_scanned_resume_has_no_parts():
    assert build_pdf_map(scanned_image_only().data) == []


def test_an_entry_the_parsed_resume_does_not_know_is_marked_unsure():
    sample = modern_two_column()
    sure = build_pdf_map(sample.data, sample.hints)
    assert all(p.sure for p in iter_parts(sure) if p.kind == "entry")
    hints = {
        "work_experience": [
            {"company": "Stripe", "title": "Lead Data Scientist"},
            {"company": "Stripe", "title": "Data Scientist"},
        ]
    }
    parts = build_pdf_map(sample.data, hints)
    entries = [p for p in iter_parts(parts) if p.kind == "entry"]
    work = [p for p in entries if p.section == "work_experience"]
    # Nielsen is not in these hints: Eve must ask before editing it.
    assert [p.sure for p in work] == [True, True, False]


def test_map_parts_serialise_for_eve():
    sample = modern_two_column()
    parts = [p.to_dict() for p in build_pdf_map(sample.data)]
    header = parts[0]
    assert header["kind"] == "header"
    assert {c["kind"] for c in header["children"]} >= {"name", "email", "phone"}
    docx = build_docx_map(Document(io.BytesIO(DOCX_SAMPLES[0]().data)))
    assert docx[0].children[0].kind == "name"

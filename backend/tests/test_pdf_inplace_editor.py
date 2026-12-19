"""Fix My Resume: editing the candidate's own PDF in place."""

import asyncio
import io
import uuid
from collections import Counter

import fitz
import pypdf
import pytest
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

import app.jobs.router as router
from app.documents.job_resume_pdf import render_job_resume_pdf
from app.documents.pdf_inplace_editor import document_sections, edit_pdf_in_place
from app.documents.resume_pages import render_pages
from app.resume_fix.chat_service import (
    apply_changes_to_resume,
    finalize_changes,
    revert_changes_from_resume,
)

W, H = A4
NAVY = HexColor("#1F3A5F")
GREY = HexColor("#444444")


def _heading(c, x, y, text, width):
    c.setFillColor(NAVY)
    c.setFont("Helvetica-Bold", 12)
    c.drawString(x, y, text)
    c.setStrokeColor(NAVY)
    c.setLineWidth(0.8)
    c.line(x, y - 3, x + width, y - 3)


def _body(c, x, y, text, size=10, font="Helvetica"):
    c.setFillColor(GREY)
    c.setFont(font, size)
    c.drawString(x, y, text)


def single_column(entries=2, bullets=2, paginate=False, off_page=False):
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)

    def footer():
        _body(c, W / 2 - 15, 30, f"Page {c.getPageNumber()}", size=8)

    y = H - 60
    c.setFillColor(NAVY)
    c.setFont("Helvetica-Bold", 20)
    c.drawString(50, y, "Asha Rao")
    y -= 18
    _body(c, 50, y, "Bengaluru | asha@example.com | linkedin.com/in/asharao")
    c.linkURL("https://linkedin.com/in/asharao", (250, y - 2, 420, y + 10))
    y -= 30
    _heading(c, 50, y, "SUMMARY", 495)
    y -= 18
    _body(
        c,
        50,
        y,
        "Backend engineer building Python services for payments at scale, with a focus",
    )
    y -= 13
    _body(c, 50, y, "on reliable APIs and clean data pipelines.")
    y -= 26
    _heading(c, 50, y, "SKILLS", 495)
    y -= 18
    _body(c, 50, y, "Python, FastAPI, PostgreSQL, Redis")
    y -= 26
    _heading(c, 50, y, "EXPERIENCE", 495)
    y -= 18
    for index in range(entries):
        _body(c, 50, y, f"Backend Engineer, Company{index} Pay", font="Helvetica-Bold")
        _body(c, 470, y, "2020 - 2023")
        y -= 14
        for bullet in range(bullets):
            if paginate and y < 60:
                footer()
                c.showPage()
                y = H - 60
            _body(c, 60, y, "•")
            _body(
                c, 70, y, f"Built REST APIs in FastAPI for team {index} item {bullet}."
            )
            y -= 13
        y -= 8
    if off_page:
        _body(c, 50, -40, "Hidden text below the page edge")
    _heading(c, 50, y, "EDUCATION", 495)
    y -= 18
    _body(c, 50, y, "B.Tech Computer Science, VTU")
    if paginate:
        footer()
    c.save()
    return buffer.getvalue()


def two_column():
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    c.setFillColor(HexColor("#E8EEF6"))
    c.rect(0, 0, 190, H, stroke=0, fill=1)
    c.setFillColor(NAVY)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(20, H - 60, "Asha Rao")
    y = H - 100
    _heading(c, 20, y, "SKILLS", 150)
    y -= 18
    for skill in ("• Python", "• FastAPI", "• PostgreSQL"):
        _body(c, 20, y, skill)
        y -= 13
    y -= 14
    _heading(c, 20, y, "EDUCATION", 150)
    y -= 18
    _body(c, 20, y, "B.Tech, VTU")
    y = H - 60
    _heading(c, 215, y, "SUMMARY", 330)
    y -= 18
    _body(c, 215, y, "Backend engineer building Python services")
    y -= 13
    _body(c, 215, y, "for payments.")
    y -= 26
    _heading(c, 215, y, "EXPERIENCE", 330)
    y -= 18
    _body(c, 215, y, "Backend Engineer, Acme Pay", font="Helvetica-Bold")
    y -= 14
    for text in ("Built REST APIs in FastAPI.", "Cut p95 latency by tuning queries."):
        _body(c, 225, y, "•")
        _body(c, 235, y, text)
        y -= 13
    c.save()
    return buffer.getvalue()


def change(**fields):
    return {
        "change_id": str(uuid.uuid4()),
        "requires_approval": True,
        "candidate_evidence": "Confirmed by the candidate",
        **fields,
    }


def parsed_lines(pdf: bytes) -> list[str]:
    """Lines as a clip-unaware parser (and most ATS) reads the file."""
    reader = pypdf.PdfReader(io.BytesIO(pdf))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    return [line.strip() for line in text.splitlines() if line.strip()]


def line_at(pdf: bytes, needle: str, page: int = 0) -> fitz.Rect:
    found = fitz.open(stream=pdf, filetype="pdf")[page].search_for(needle)
    assert found, needle
    return found[0]


def assert_no_duplicates(pdf: bytes):
    counts = Counter(parsed_lines(pdf))
    repeated = {
        line
        for line, count in counts.items()
        if count > 1 and line not in {"2020 - 2023", "\x7f", "•"}
    }
    assert not repeated


def test_skill_is_appended_on_the_same_line_in_the_same_style():
    source = single_column()
    result = edit_pdf_in_place(
        source, [change(section="skills", action="add_skill", content="Kubernetes")]
    )
    assert result.fallback_ids == []
    pdf = result.pdf
    assert fitz.open(stream=pdf, filetype="pdf").page_count == 1
    # Read in order: the new skill directly follows the existing ones.
    lines = parsed_lines(pdf)
    at = lines.index("Python, FastAPI, PostgreSQL, Redis")
    assert lines[at + 1] == ", Kubernetes"
    # Same baseline as the original skills line; nothing else moved.
    assert (
        abs(line_at(pdf, "Kubernetes").y0 - line_at(source, "Python, FastAPI").y0) < 0.5
    )
    assert abs(line_at(pdf, "EDUCATION").y0 - line_at(source, "EDUCATION").y0) < 0.5
    page = fitz.open(stream=pdf, filetype="pdf")[0]
    spans = [
        span
        for block in page.get_text("dict")["blocks"]
        for line in block.get("lines", [])
        for span in line["spans"]
        if "Kubernetes" in span["text"]
    ]
    assert spans and round(spans[0]["size"]) == 10 and spans[0]["color"] == 0x444444
    assert_no_duplicates(pdf)


def test_skill_is_added_in_place_to_a_resume_that_was_edited_before():
    # A re-uploaded Eve copy already uses the editor's font name inside its
    # content; the new text must still be readable by ATS-style parsers
    # instead of falling back to a continuation page.
    edited = edit_pdf_in_place(
        single_column(),
        [change(section="skills", action="add_skill", content="Kubernetes")],
    ).pdf
    result = edit_pdf_in_place(
        edited, [change(section="skills", action="add_skill", content="Docker")]
    )
    assert result.fallback_ids == []
    pdf = result.pdf
    assert fitz.open(stream=pdf, filetype="pdf").page_count == 1
    assert "Docker" in " ".join(parsed_lines(pdf))
    assert abs(line_at(pdf, "Docker").y0 - line_at(edited, "Kubernetes").y0) < 0.5


def categorised_skills():
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    y = H - 60
    _heading(c, 50, y, "TECHNICAL SKILLS", 495)
    for label, values in (
        ("Programming Languages:", "Python"),
        ("Databases:", "PostgreSQL, SQL"),
        ("Version Control:", "Git, GitHub"),
    ):
        y -= 14
        _body(c, 50, y, label, font="Helvetica-Bold")
        _body(c, 50 + c.stringWidth(label, "Helvetica-Bold", 10) + 3, y, values)
    y -= 26
    _heading(c, 50, y, "EDUCATION", 495)
    y -= 18
    _body(c, 50, y, "B.Tech Computer Science, VTU")
    c.save()
    return buffer.getvalue()


def test_skill_joins_the_category_line_it_names():
    source = categorised_skills()
    result = edit_pdf_in_place(
        source,
        [
            change(
                section="skills",
                action="add_skill",
                content="Redis",
                target_entry_identifier="Databases",
            ),
            change(
                section="skills",
                action="add_skill",
                content="Go",
                target_entry_identifier="Programming Languages",
            ),
        ],
    )
    assert result.fallback_ids == []
    pdf = result.pdf
    assert abs(line_at(pdf, "Redis").y0 - line_at(source, "PostgreSQL").y0) < 0.5
    assert abs(line_at(pdf, ", Go").y0 - line_at(source, "Python").y0) < 0.5
    assert abs(line_at(pdf, "EDUCATION").y0 - line_at(source, "EDUCATION").y0) < 0.5
    assert_no_duplicates(pdf)


def test_skill_without_a_named_category_joins_its_family_line():
    source = categorised_skills()
    result = edit_pdf_in_place(
        source,
        [
            change(section="skills", action="add_skill", content="MongoDB"),
            change(section="skills", action="add_skill", content="TypeScript"),
        ],
    )
    assert result.fallback_ids == []
    pdf = result.pdf
    assert abs(line_at(pdf, "MongoDB").y0 - line_at(source, "PostgreSQL").y0) < 0.5
    assert abs(line_at(pdf, "TypeScript").y0 - line_at(source, "Python").y0) < 0.5
    assert_no_duplicates(pdf)


def test_rewrite_replaces_wording_without_leaving_the_old_text():
    source = single_column()
    result = edit_pdf_in_place(
        source,
        [
            change(
                section="summary",
                action="replace_text",
                original_text=(
                    "Backend engineer building Python services for payments at scale, "
                    "with a focus on reliable APIs and clean data pipelines."
                ),
                content=(
                    "Backend engineer building Python platform services for "
                    "payments at scale, focused on reliable APIs and clean data "
                    "pipelines."
                ),
            )
        ],
    )
    assert result.fallback_ids == []
    text = " ".join(parsed_lines(result.pdf))
    assert "platform services" in text
    assert "with a focus" not in text
    assert_no_duplicates(result.pdf)


def test_new_bullet_goes_under_its_entry_and_pushes_the_rest_down():
    source = single_column()
    result = edit_pdf_in_place(
        source,
        [
            change(
                section="work_experience",
                action="add_detail",
                target_entry_identifier="Company0 Pay",
                content="Deployed services to Kubernetes with Helm charts.",
            )
        ],
    )
    assert result.fallback_ids == []
    pdf = result.pdf
    added = line_at(pdf, "Deployed services")
    last_bullet = line_at(pdf, "Built REST APIs in FastAPI for team 0 item 1.")
    next_entry = line_at(pdf, "Company1 Pay")
    # Directly below the entry's last bullet at the normal line spacing.
    assert 11 < added.y0 - last_bullet.y0 < 15
    assert added.x0 == pytest.approx(last_bullet.x0, abs=0.5)
    assert next_entry.y0 > added.y0
    assert next_entry.y0 - line_at(source, "Company1 Pay").y0 == pytest.approx(
        13, abs=1
    )
    # Its bullet glyph is copied from the candidate's own bullets.
    assert (
        parsed_lines(pdf).count("Deployed services to Kubernetes with Helm charts.")
        == 1
    )
    # The contact link still points at the same place.
    links = fitz.open(stream=pdf, filetype="pdf")[0].get_links()
    assert any(link.get("uri") == "https://linkedin.com/in/asharao" for link in links)
    assert_no_duplicates(pdf)


def test_new_bullet_goes_after_the_roles_second_bullet():
    source = single_column(bullets=4)
    result = edit_pdf_in_place(
        source,
        [
            change(
                section="work_experience",
                action="add_detail",
                target_entry_identifier="Company0 Pay",
                content="Shipped Docker images for every service.",
            )
        ],
    )
    assert result.fallback_ids == []
    # Bullet glyphs parse as lines of their own; only the text matters.
    lines = [line for line in parsed_lines(result.pdf) if len(line) > 2]
    added = lines.index("Shipped Docker images for every service.")
    assert lines[added - 1].endswith("team 0 item 1.")
    assert lines[added + 1].endswith("team 0 item 2.")
    # The rest of the role moves down by one line.
    moved = "Built REST APIs in FastAPI for team 0 item 2."
    assert line_at(result.pdf, moved).y0 - line_at(source, moved).y0 == pytest.approx(
        13, abs=1
    )
    assert_no_duplicates(result.pdf)


def test_two_column_edit_stays_in_its_column():
    source = two_column()
    result = edit_pdf_in_place(
        source,
        [
            change(section="skills", action="add_skill", content="Kubernetes"),
            change(
                section="work_experience",
                action="add_detail",
                target_entry_identifier="Acme Pay",
                content="Deployed services to Kubernetes.",
            ),
        ],
    )
    assert result.fallback_ids == []
    pdf = result.pdf
    skill = line_at(pdf, "Kubernetes")
    assert skill.x1 < 190  # inside the sidebar
    assert line_at(pdf, "EDUCATION").y0 > line_at(source, "EDUCATION").y0
    # The right column's existing lines did not move.
    assert line_at(pdf, "SUMMARY").y0 == pytest.approx(
        line_at(source, "SUMMARY").y0, abs=0.3
    )
    assert line_at(pdf, "Deployed services").x0 > 190
    assert_no_duplicates(pdf)


def test_overflow_moves_whole_lines_to_the_next_page_and_keeps_footers():
    source = single_column(entries=7, bullets=7, paginate=True)
    assert fitz.open(stream=source, filetype="pdf").page_count == 2
    result = edit_pdf_in_place(
        source,
        [
            change(
                section="work_experience",
                action="add_detail",
                target_entry_identifier="Company0 Pay",
                content=(
                    "Deployed services to Kubernetes with Helm charts and rolling "
                    "updates."
                ),
            )
        ],
    )
    assert result.fallback_ids == []
    doc = fitz.open(stream=result.pdf, filetype="pdf")
    assert doc.page_count == 2
    footers = [
        [
            b[4].strip()
            for b in page.get_text("blocks")
            if b[4].strip().startswith("Page ")
        ]
        for page in doc
    ]
    assert footers == [["Page 1"], ["Page 2"]]
    lines = parsed_lines(result.pdf)
    # Reading order is preserved across the page break.
    numbered = [line for line in lines if line.startswith("Built REST APIs")]
    expected = [
        f"Built REST APIs in FastAPI for team {e} item {b}."
        for e in range(7)
        for b in range(7)
    ]
    assert [line.lstrip("•\x7f ").strip() for line in numbered] == expected
    assert_no_duplicates(result.pdf)


def test_change_for_a_section_the_resume_lacks_is_left_out():
    # Fix My Resume never invents a section: the change is reported instead.
    source = single_column()
    certification = change(
        section="certifications",
        action="add_entry",
        content="CKA: Certified Kubernetes Administrator",
    )
    result = edit_pdf_in_place(source, [certification])
    assert result.applied_ids == []
    assert result.fallback_ids == [certification["change_id"]]
    assert result.pdf == source
    assert "CERTIFICATIONS" not in " ".join(parsed_lines(result.pdf)).upper()


def test_unplaceable_change_is_left_out_without_a_continuation_page(tmp_path):
    source = tmp_path / "resume.pdf"
    source.write_bytes(single_column())
    placed = change(section="skills", action="add_skill", content="Kubernetes")
    unplaced = change(
        section="work_experience",
        action="add_detail",
        target_entry_identifier="Unknown Corp",
        content="Led the migration to Kubernetes.",
    )
    out = tmp_path / "edited.pdf"
    rendered = render_job_resume_pdf(source, out, [placed, unplaced])
    assert rendered.applied_ids == [placed["change_id"]]
    assert rendered.unplaced_ids == [unplaced["change_id"]]
    doc = fitz.open(out)
    assert doc.page_count == 1
    text = doc[0].get_text()
    assert "Kubernetes" in text
    assert "Resume Continuation" not in text
    assert "Led the migration" not in text


def test_several_skills_join_the_existing_skills_line_together():
    # Two skills approved together used to collide on the same line: the
    # second one ended up in a new Skills section on a continuation page.
    source = single_column()
    first = change(section="skills", action="add_skill", content="Kubernetes")
    second = change(section="skills", action="add_skill", content="Docker")
    result = edit_pdf_in_place(source, [first, second])
    assert result.fallback_ids == []
    assert set(result.applied_ids) == {first["change_id"], second["change_id"]}
    lines = parsed_lines(result.pdf)
    at = lines.index("Python, FastAPI, PostgreSQL, Redis")
    assert lines[at + 1] == ", Kubernetes, Docker"
    assert fitz.open(stream=result.pdf, filetype="pdf").page_count == 1
    assert (
        abs(line_at(result.pdf, "Docker").y0 - line_at(source, "Python, FastAPI").y0)
        < 0.5
    )
    assert_no_duplicates(result.pdf)


def test_several_skills_join_a_categorised_skills_section():
    source = categorised_skills()
    result = edit_pdf_in_place(
        source,
        [
            change(section="skills", action="add_skill", content="Kubernetes"),
            change(section="skills", action="add_skill", content="Docker"),
            change(
                section="skills",
                action="add_skill",
                content="Redis",
                target_entry_identifier="Databases",
            ),
        ],
    )
    assert result.fallback_ids == []
    pdf = result.pdf
    assert abs(line_at(pdf, "Docker").y0 - line_at(source, "Git, GitHub").y0) < 0.5
    assert abs(line_at(pdf, "Redis").y0 - line_at(source, "PostgreSQL").y0) < 0.5
    assert fitz.open(stream=pdf, filetype="pdf").page_count == 1
    assert len(parsed_lines(pdf)) == len(parsed_lines(source)) + 2
    assert_no_duplicates(pdf)


def test_document_sections_lists_only_the_resume_sections():
    assert document_sections(single_column()) == {
        "summary",
        "skills",
        "work_experience",
        "education",
    }
    assert document_sections(b"not a pdf") == set()


def test_chat_drops_changes_for_sections_the_resume_does_not_have():
    resume = {"skills": ["Python"], "certifications": []}
    raw = [
        {
            "section": "certifications",
            "action": "add_entry",
            "content": "AWS Certified Developer",
            "candidate_evidence": "I am AWS Certified Developer",
            "target_entry_identifier": None,
            "original_text": None,
        },
        {
            "section": "skills",
            "action": "add_skill",
            "content": "Docker",
            "candidate_evidence": "I use Docker",
            "target_entry_identifier": None,
            "original_text": None,
        },
    ]
    trusted = "i am aws certified developer. i use docker"
    accepted = finalize_changes(
        raw, resume, trusted, document_sections={"skills", "summary"}
    )
    assert [item["section"] for item in accepted] == ["skills"]
    # Unknown sections (e.g. unreadable file): nothing is filtered.
    assert len(finalize_changes(raw, resume, trusted)) == 2


def test_unplaced_changes_are_undone_in_the_structured_resume():
    resume = {
        "bio": "Builds Python services. Ships fast.",
        "skills": ["Python", "Docker"],
        "work_experience": [
            {"company": "Acme", "description": "• Built APIs.\n• Ran Kubernetes."}
        ],
        "certifications": ["CKA"],
        "projects": [{"title": "Eve", "description": ""}],
    }
    patch = revert_changes_from_resume(
        resume,
        [
            {"section": "skills", "action": "add_skill", "content": "docker"},
            {"section": "summary", "action": "add_detail", "content": "Ships fast."},
            {
                "section": "work_experience",
                "action": "add_detail",
                "target_entry_identifier": "Acme",
                "content": "Ran Kubernetes.",
            },
            {"section": "certifications", "action": "add_entry", "content": "CKA"},
            {"section": "projects", "action": "add_entry", "content": "Eve"},
        ],
    )
    assert patch["skills"] == ["Python"]
    assert patch["bio"] == "Builds Python services."
    assert patch["work_experience"][0]["description"] == "• Built APIs."
    assert patch["certifications"] == []
    assert patch["projects"] == []
    rewritten = revert_changes_from_resume(
        {"bio": "Builds Python and Go services."},
        [
            {
                "section": "summary",
                "action": "replace_text",
                "original_text": "Builds Python services.",
                "content": "Builds Python and Go services.",
            }
        ],
    )
    assert rewritten == {"bio": "Builds Python services."}


def test_hidden_off_page_text_falls_back_instead_of_duplicating():
    source = single_column(off_page=True)
    result = edit_pdf_in_place(
        source,
        [
            change(
                section="work_experience",
                action="add_detail",
                target_entry_identifier="Company0 Pay",
                content="Deployed services to Kubernetes.",
            )
        ],
    )
    # Either placed cleanly or sent to the fallback: never duplicated text.
    if result.applied_ids:
        assert_no_duplicates(result.pdf)
    else:
        assert result.pdf == source


def test_preview_pages_report_lines_and_change_highlights(tmp_path):
    source = tmp_path / "resume.pdf"
    source.write_bytes(single_column())
    skill = change(section="skills", action="add_skill", content="Kubernetes")
    rendered = render_job_resume_pdf(source, tmp_path / "draft.pdf", [skill])
    pages = render_pages(
        rendered.path.read_bytes(), highlights=rendered.highlights, changes=[skill]
    )
    assert len(pages) == 1
    page = pages[0]
    assert page["image"].startswith("data:image/png;base64,")
    assert page["width"] == pytest.approx(595.28, abs=0.1)
    assert [h["change_id"] for h in page["highlights"]] == [skill["change_id"]]
    texts = [line["text"] for line in page["lines"]]
    assert "Built REST APIs in FastAPI for team 0 item 0." in texts  # bullet stripped


def test_chat_accepts_a_rewrite_quoted_from_the_uploaded_document():
    resume = {"bio": "Engineer.", "skills": [], "work_experience": [], "projects": []}
    raw = {
        "section": "summary",
        "action": "replace_text",
        "original_text": "Open source contributor to FastAPI",
        "content": "Open source contributor to FastAPI and Pydantic",
        "candidate_evidence": "I contribute to FastAPI and Pydantic",
        "target_entry_identifier": None,
    }
    trusted = "i contribute to fastapi and pydantic"
    assert finalize_changes([raw], resume, trusted) == []
    accepted = finalize_changes(
        [raw],
        resume,
        trusted,
        document_text="Asha\nOpen source contributor\nto FastAPI\n",
    )
    assert len(accepted) == 1 and accepted[0]["target_entry"] is None


def test_page_edit_is_mirrored_into_the_structured_resume():
    resume = {
        "headline": "Backend Engineer",
        "bio": "Builds Python services.",
        "work_experience": [{"company": "Acme", "description": "Built REST APIs."}],
    }
    patch = apply_changes_to_resume(
        resume,
        [
            {
                "section": "document",
                "action": "replace_text",
                "original_text": "Built REST APIs.",
                "content": "Built REST and gRPC APIs.",
            },
            {
                "section": "document",
                "action": "replace_text",
                "original_text": "Backend Engineer",
                "content": "Platform Engineer",
            },
        ],
    )
    assert patch["work_experience"][0]["description"] == "Built REST and gRPC APIs."
    assert patch["headline"] == "Platform Engineer"


@pytest.fixture
def draft_env(monkeypatch, tmp_path):
    original = tmp_path / "resume.pdf"
    original.write_bytes(single_column())
    saved_change = change(section="skills", action="add_skill", content="Kubernetes")
    state = {
        "scoped": {"parsed_resume_json": {"_applied_document_changes": [saved_change]}}
    }

    async def candidate_row(_cid):
        return {"raw_data": {"original_resume_storage_key": "resume.pdf"}}

    async def job_row(*_):
        return {"id": "job-1"}

    async def scoped_state(*_):
        return state["scoped"]

    monkeypatch.setattr(router, "_authorize_candidate", lambda *_: None)
    monkeypatch.setattr(router, "_get_candidate_row", candidate_row, raising=False)
    monkeypatch.setattr(router, "_get_job_match_improvement_row", job_row)
    monkeypatch.setattr(router, "get_recommendation_resume_state", scoped_state)
    monkeypatch.setattr(
        router, "_parse_raw_data", lambda value: value or {}, raising=False
    )
    monkeypatch.setattr(
        router, "_resolve_candidate_document_path", lambda *_: original, raising=False
    )
    return saved_change


def test_draft_endpoint_renders_saved_and_unsaved_changes(draft_env):
    unsaved = change(
        section="work_experience",
        action="add_detail",
        target_entry_identifier="Company0 Pay",
        content="Deployed services to Kubernetes.",
    )
    result = asyncio.run(
        router.render_resume_draft(
            "cand", "rec", router.ResumeDraftRequest(document_changes=[unsaved]), None
        )
    )
    assert result["mime"] == "application/pdf"
    assert set(result["applied_change_ids"]) == {
        draft_env["change_id"],
        unsaved["change_id"],
    }
    assert result["unplaced_change_ids"] == []
    assert result["warning"] is None
    assert result["saved_change_ids"] == [draft_env["change_id"]]
    marked = {h["change_id"] for h in result["pages"][0]["highlights"]}
    assert {draft_env["change_id"], unsaved["change_id"]} <= marked


def test_draft_endpoint_rejects_unapproved_changes(draft_env):
    bad = change(section="skills", action="add_skill", content="Go")
    bad["requires_approval"] = False
    with pytest.raises(router.HTTPException) as caught:
        asyncio.run(
            router.render_resume_draft(
                "cand", "rec", router.ResumeDraftRequest(document_changes=[bad]), None
            )
        )
    assert caught.value.status_code == 422


def test_draft_endpoint_falls_back_to_the_original_when_changes_fail(
    draft_env, monkeypatch
):
    real = router._render_resume_draft
    calls = []

    def flaky(original, mime, changes):
        calls.append(len(changes))
        if changes:
            raise RuntimeError("engine failure")
        return real(original, mime, changes)

    monkeypatch.setattr(router, "_render_resume_draft", flaky)
    unsaved = change(section="skills", action="add_skill", content="Go")
    result = asyncio.run(
        router.render_resume_draft(
            "cand", "rec", router.ResumeDraftRequest(document_changes=[unsaved]), None
        )
    )
    assert calls == [2, 1, 0]
    assert result["pages"] and result["warning"]
    assert result["applied_change_ids"] == []


def test_draft_endpoint_finds_the_resume_through_the_profile_path(
    draft_env, monkeypatch, tmp_path
):
    original = tmp_path / "resume.pdf"

    async def candidate_row(_cid):
        return {"raw_data": {}, "resume_file_path": "resume.pdf"}

    monkeypatch.setattr(router, "_get_candidate_row", candidate_row, raising=False)
    monkeypatch.setattr(
        router,
        "_resolve_candidate_document_path",
        lambda _cid, _kind, key: original if key == "resume.pdf" else None,
        raising=False,
    )
    result = asyncio.run(
        router.render_resume_draft(
            "cand", "rec", router.ResumeDraftRequest(document_changes=[]), None
        )
    )
    assert result["pages"]


def test_draft_endpoint_hides_a_saved_change_the_candidate_undid(draft_env):
    result = asyncio.run(
        router.render_resume_draft(
            "cand",
            "rec",
            router.ResumeDraftRequest(removed_change_ids=[draft_env["change_id"]]),
            None,
        )
    )
    assert result["applied_change_ids"] == []
    assert result["saved_change_ids"] == []
    texts = [line["text"] for line in result["pages"][0]["lines"]]
    assert not any("Kubernetes" in text for text in texts)

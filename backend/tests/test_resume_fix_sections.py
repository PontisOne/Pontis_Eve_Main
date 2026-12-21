"""Fix My Resume section view: remove and move parts of the candidate's file."""

import uuid

import pytest
from docx import Document

import app.jobs.router as router
import app.resume_fix.chat_service as chat
from app.documents.docx_editor import apply_changes as apply_docx_changes
from app.documents.pdf_inplace_editor import edit_pdf_in_place
from app.resume_fix.outline_service import resume_outline
from tests.test_pdf_inplace_editor import (
    change,
    line_at,
    parsed_lines,
    single_column,
    two_column,
)


def _flat(nodes, depth=0):
    for node in nodes:
        yield depth, node
        yield from _flat(node["children"], depth + 1)


def _key(nodes, kind, needle):
    return next(
        node["key"]
        for _depth, node in _flat(nodes)
        if node["kind"] == kind and needle in node["label"]
    )


@pytest.fixture
def pdf_path(tmp_path):
    path = tmp_path / "resume.pdf"
    path.write_bytes(single_column())
    return path


def test_outline_lists_sections_entries_bullets_and_skills(pdf_path):
    nodes = resume_outline(pdf_path, [])
    shape = [(depth, node["kind"], node["label"][:22]) for depth, node in _flat(nodes)]
    assert shape[:7] == [
        (0, "section", "SUMMARY"),
        (0, "section", "SKILLS"),
        (1, "skill", "Python"),
        (1, "skill", "FastAPI"),
        (1, "skill", "PostgreSQL"),
        (1, "skill", "Redis"),
        (0, "section", "EXPERIENCE"),
    ]
    entry = next(node for _d, node in _flat(nodes) if node["kind"] == "entry")
    assert entry["label"] == "Backend Engineer, Company0 Pay"
    assert [child["kind"] for child in entry["children"]] == ["bullet", "bullet"]
    # The first entry can go down, not up; its first bullet likewise.
    assert (entry["can_move_up"], entry["can_move_down"]) == (False, True)
    assert entry["children"][0]["can_move_down"] is True
    assert all(node["can_remove"] for _d, node in _flat(nodes))


def test_outline_follows_this_jobs_changes(pdf_path):
    nodes = resume_outline(pdf_path, [])
    first = _key(nodes, "entry", "Company0")
    changes = [
        change(
            section="work_experience",
            action="move_item",
            item_key=first,
            direction="down",
            content="",
        ),
        change(
            section="skills", action="remove_text", original_text="Redis", content=""
        ),
        change(
            section="work_experience",
            action="replace_text",
            original_text="Company1",
            content="Globex",
        ),
        change(section="skills", action="add_skill", content="Kubernetes"),
    ]
    after = resume_outline(pdf_path, changes)
    entries = [node["label"] for _d, node in _flat(after) if node["kind"] == "entry"][
        :2
    ]
    assert entries == ["Backend Engineer, Globex Pay", "Backend Engineer, Company0 Pay"]
    skills = [
        node["label"]
        for _d, node in _flat(after)
        if node["section"] == "skills" and _d == 1
    ]
    assert skills == ["Python", "FastAPI", "PostgreSQL", "Kubernetes"]
    added = next(node for _d, node in _flat(after) if node["kind"] == "added")
    assert added["change_id"] == changes[3]["change_id"]


def test_two_column_sections_do_not_move_across_columns(tmp_path):
    path = tmp_path / "two.pdf"
    path.write_bytes(two_column())
    nodes = resume_outline(path, [])
    education = next(node for node in nodes if node["label"] == "EDUCATION")
    assert education["can_move_up"] is True  # above it in its own column
    assert education["can_move_down"] is False  # the next one is in the other column
    assert education["move_note"]


def test_pdf_moves_an_entry_and_a_bullet_in_place(pdf_path):
    source = pdf_path.read_bytes()
    nodes = resume_outline(pdf_path, [])
    entry = _key(nodes, "entry", "Company0")
    bullet = _key(nodes, "bullet", "team 1 item 0")
    result = edit_pdf_in_place(
        source,
        [
            change(
                section="work_experience",
                action="move_item",
                item_key=entry,
                direction="down",
                content="",
            ),
            change(
                section="work_experience",
                action="move_item",
                item_key=bullet,
                direction="down",
                content="",
            ),
        ],
    )
    assert result.fallback_ids == []
    assert (
        line_at(result.pdf, "Company1 Pay").y0 < line_at(result.pdf, "Company0 Pay").y0
    )
    assert (
        line_at(result.pdf, "team 1 item 1").y0
        < line_at(result.pdf, "team 1 item 0").y0
    )
    # Nothing is lost or doubled, and the rest of the page stays put.
    assert sorted(parsed_lines(result.pdf)) == sorted(parsed_lines(source))
    assert line_at(result.pdf, "EDUCATION").y0 == pytest.approx(
        line_at(source, "EDUCATION").y0, abs=0.5
    )


def test_pdf_removes_a_whole_entry_and_section(pdf_path):
    source = pdf_path.read_bytes()
    nodes = resume_outline(pdf_path, [])
    result = edit_pdf_in_place(
        source,
        [
            change(
                section="work_experience",
                action="remove_item",
                item_key=_key(nodes, "entry", "Company0"),
                content="",
            ),
            change(
                section="skills",
                action="remove_item",
                item_key=_key(nodes, "section", "SKILLS"),
                content="",
            ),
        ],
    )
    assert result.fallback_ids == []
    text = " ".join(parsed_lines(result.pdf))
    assert "Company0" not in text and "team 0" not in text
    assert "SKILLS" not in text and "PostgreSQL" not in text
    assert "Company1 Pay" in text and "EDUCATION" in text
    assert line_at(result.pdf, "EDUCATION").y0 < line_at(source, "EDUCATION").y0 - 80


def test_pdf_unknown_or_impossible_item_is_left_out(pdf_path):
    source = pdf_path.read_bytes()
    nodes = resume_outline(pdf_path, [])
    edge = change(
        section="work_experience",
        action="move_item",
        item_key=_key(nodes, "entry", "Company0"),
        direction="up",
        content="",
    )
    missing = change(
        section="work_experience",
        action="remove_item",
        item_key="entry:999",
        content="",
    )
    result = edit_pdf_in_place(source, [edge, missing])
    assert set(result.fallback_ids) == {edge["change_id"], missing["change_id"]}


def test_docx_removes_and_moves_paragraphs(tmp_path):
    document = Document()
    for text in (
        "Asha Rao",
        "SUMMARY",
        "Engineer.",
        "SKILLS",
        "Python, Docker",
        "EXPERIENCE",
        "Engineer, Acme | 2020",
    ):
        document.add_paragraph(text)
    document.add_paragraph("Built APIs", style="List Bullet")
    document.add_paragraph("Led releases", style="List Bullet")
    document.add_paragraph("Intern, Globex | 2019")
    document.add_paragraph("Wrote tests", style="List Bullet")
    document.add_paragraph("EDUCATION")
    document.add_paragraph("B.Tech, VTU")
    source = tmp_path / "resume.docx"
    document.save(source)
    nodes = resume_outline(source, [])
    edits = [
        change(
            section="work_experience",
            action="move_item",
            item_key=_key(nodes, "bullet", "Built APIs"),
            direction="down",
            content="",
        ),
        change(
            section="work_experience",
            action="move_item",
            item_key=_key(nodes, "entry", "Acme"),
            direction="down",
            content="",
        ),
        change(
            section="summary",
            action="remove_item",
            item_key=_key(nodes, "section", "SUMMARY"),
            content="",
        ),
        change(
            section="education",
            action="move_item",
            item_key=_key(nodes, "section", "EDUCATION"),
            direction="up",
            content="",
        ),
    ]
    apply_docx_changes(source, tmp_path / "out.docx", edits)
    assert [p.text for p in Document(tmp_path / "out.docx").paragraphs] == [
        "Asha Rao",
        "SKILLS",
        "Python, Docker",
        "EDUCATION",
        "B.Tech, VTU",
        "EXPERIENCE",
        "Intern, Globex | 2019",
        "Wrote tests",
        "Engineer, Acme | 2020",
        "Led releases",
        "Built APIs",
    ]
    after = resume_outline(source, edits)
    assert [node["label"] for node in after] == ["SKILLS", "EDUCATION", "EXPERIENCE"]


def test_removed_entry_leaves_the_scored_copy_and_comes_back_on_undo():
    resume = {
        "skills": ["Python"],
        "bio": "Engineer.",
        "work_experience": [
            {
                "title": "Backend Engineer",
                "company": "Company0 Pay",
                "description": ["Built APIs"],
            },
            {"title": "Intern", "company": "Globex", "description": ["Wrote tests"]},
        ],
    }
    entry = change(
        section="work_experience",
        action="remove_item",
        item_kind="entry",
        item_key="entry:8",
        original_text="Backend Engineer, Company0 Pay\nBuilt APIs",
        content="",
    )
    summary = change(
        section="summary",
        action="remove_item",
        item_kind="section",
        item_key="section:2",
        original_text="SUMMARY\nEngineer.",
        content="",
    )
    applied = chat.apply_changes_to_resume(resume, [entry, summary])
    assert [item["company"] for item in applied["work_experience"]] == ["Globex"]
    assert applied["bio"] == ""
    restored = chat.revert_changes_from_resume({**resume, **applied}, [entry, summary])
    assert restored["work_experience"] == resume["work_experience"]
    assert restored["bio"] == "Engineer."
    assert chat.describe_change(entry) == 'removed "Backend Engineer, Company0 Pay"'


def test_draft_accepts_section_view_changes_and_rejects_bad_ones():
    base = {
        "section": "work_experience",
        "content": "",
        "candidate_evidence": "section view",
        "requires_approval": True,
    }
    ok = router._draft_changes(
        [
            {
                **base,
                "change_id": str(uuid.uuid4()),
                "action": "remove_item",
                "item_key": "entry:8",
            },
            {
                **base,
                "change_id": str(uuid.uuid4()),
                "action": "move_item",
                "item_key": "entry:8",
                "direction": "up",
            },
        ]
    )
    assert [item["action"] for item in ok] == ["remove_item", "move_item"]
    for bad in (
        {**base, "change_id": str(uuid.uuid4()), "action": "remove_item"},
        {
            **base,
            "change_id": str(uuid.uuid4()),
            "action": "move_item",
            "item_key": "entry:8",
            "direction": "left",
        },
    ):
        with pytest.raises(router.HTTPException):
            router._draft_changes([bad])


@pytest.mark.asyncio
async def test_outline_route_uses_saved_and_unsaved_changes(monkeypatch, pdf_path):
    monkeypatch.setattr(router, "_authorize_candidate", lambda *_: None)

    async def candidate(_cid):
        return {}

    async def job(*_):
        return {"id": "job-1"}

    async def original(*_):
        return pdf_path

    removed = change(
        section="skills", action="remove_text", original_text="Redis", content=""
    )

    async def scoped(*_):
        return {"parsed_resume_json": {"_applied_document_changes": [removed]}}

    monkeypatch.setattr(router, "_get_candidate_row", candidate)
    monkeypatch.setattr(router, "_get_job_match_improvement_row", job)
    monkeypatch.setattr(router, "_original_resume_file", original)
    monkeypatch.setattr(router, "get_recommendation_resume_state", scoped)
    monkeypatch.setattr(router, "_parse_raw_data", lambda value: value or {})
    unsaved = change(
        section="skills", action="remove_text", original_text="FastAPI", content=""
    )

    result = await router.resume_outline(
        "cand", "rec", router.ResumeDraftRequest(document_changes=[unsaved])
    )

    assert result["supported"] is True
    skills = next(node for node in result["sections"] if node["section"] == "skills")
    assert [child["label"] for child in skills["children"]] == ["Python", "PostgreSQL"]


def _after(pdf: bytes, label: str) -> str:
    """The values printed after a bold "Databases:" style label."""
    lines = parsed_lines(pdf)
    return lines[lines.index(label) + 1]


def test_pdf_removes_sql_without_touching_postgresql(tmp_path):
    # "SQL" is a word of "PostgreSQL": it used to match twice, so the
    # removal was left out ("doesn't fit into an existing section").
    from tests.test_pdf_inplace_editor import categorised_skills

    source = categorised_skills()
    path = tmp_path / "resume.pdf"
    path.write_bytes(source)
    nodes = resume_outline(path, [])
    by_text = change(
        section="skills", action="remove_text", original_text="SQL", content=""
    )
    result = edit_pdf_in_place(source, [by_text])
    assert result.fallback_ids == []
    assert _after(result.pdf, "Databases:") == "PostgreSQL"
    keyed = change(
        section="skills",
        action="remove_text",
        original_text="SQL",
        content="",
        item_key=next(
            node["key"]
            for _d, node in _flat(nodes)
            if node["kind"] == "skill" and node["label"] == "SQL"
        ),
    )
    result = edit_pdf_in_place(source, [keyed])
    assert result.fallback_ids == []
    assert _after(result.pdf, "Databases:") == "PostgreSQL"
    skills = [
        node["label"]
        for _d, node in _flat(resume_outline(path, [keyed]))
        if node["kind"] == "skill"
    ]
    assert "SQL" not in skills and "PostgreSQL" in skills


def test_docx_skill_key_removes_that_token_only(tmp_path):
    document = Document()
    for text in ("SKILLS", "SQL Server, SQL, Python", "EDUCATION", "B.Tech, VTU"):
        document.add_paragraph(text)
    source = tmp_path / "resume.docx"
    document.save(source)
    nodes = resume_outline(source, [])
    key = next(
        node["key"]
        for _d, node in _flat(nodes)
        if node["kind"] == "skill" and node["label"] == "SQL"
    )
    edit = change(
        section="skills",
        action="remove_text",
        original_text="SQL",
        content="",
        item_key=key,
    )
    destination = tmp_path / "edited.docx"
    apply_docx_changes(source, destination, [edit])
    texts = [p.text for p in Document(str(destination)).paragraphs]
    assert "SQL Server, Python" in texts


def test_scored_copy_removes_the_whole_skill_not_part_of_another():
    resume = {"skills": ["PostgreSQL", "SQL Server", "SQL", "Python"]}
    edit = change(
        section="skills", action="remove_text", original_text="SQL", content=""
    )
    updated = chat.apply_changes_to_resume(resume, [edit])
    assert updated["skills"] == ["PostgreSQL", "SQL Server", "Python"]
    # Only an exact item is taken; "Java" never trims "JavaScript".
    edit = change(
        section="skills", action="remove_text", original_text="Java", content=""
    )
    untouched = chat.apply_changes_to_resume({"skills": ["JavaScript"]}, [edit])
    assert untouched.get("skills", ["JavaScript"]) == ["JavaScript"]


def _skills_line_ending_in_docker():
    import io

    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    from tests.test_pdf_inplace_editor import _body, _heading

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    y = A4[1] - 60
    _heading(c, 50, y, "TECHNICAL SKILLS", 495)
    y -= 14
    label = "DevOps & Tools:"
    _body(c, 50, y, label, font="Helvetica-Bold")
    _body(
        c,
        50 + c.stringWidth(label, "Helvetica-Bold", 10) + 3,
        y,
        "Cloud Deployment, AWS (EC2, S3, VPC, IAM), Git, Docker",
    )
    y -= 26
    _heading(c, 50, y, "EDUCATION", 495)
    _body(c, 50, y - 18, "B.Tech, VTU")
    c.save()
    return buffer.getvalue()


def _words_on_line(pdf: bytes, needle: str) -> list[tuple[float, str]]:
    import fitz

    page = fitz.open(stream=pdf, filetype="pdf")[0]
    y = page.search_for(needle)[0].y0
    return [(w[0], w[4]) for w in page.get_text("words") if abs(w[1] - y) < 2]


def test_pdf_removes_the_last_skill_of_a_line():
    # Taking ", Docker" off the end used to clip the "t" of "Git" and fail.
    source = _skills_line_ending_in_docker()
    removal = change(
        section="skills", action="remove_text", original_text="Docker", content=""
    )
    result = edit_pdf_in_place(source, [removal])
    assert result.fallback_ids == []
    words = [w for _x, w in _words_on_line(result.pdf, "DevOps")]
    assert words[-1] == "Git" and "Docker" not in words


@pytest.mark.parametrize("removal_first", [False, True])
def test_pdf_skill_added_to_a_line_follows_a_removal_without_a_gap(removal_first):
    source = _skills_line_ending_in_docker()
    added = change(
        section="skills",
        action="add_skill",
        content="Kafka",
        target_entry_identifier="DevOps & Tools",
    )
    removal = change(
        section="skills", action="remove_text", original_text="Docker", content=""
    )
    changes = [removal, added] if removal_first else [added, removal]
    result = edit_pdf_in_place(source, changes)
    assert result.fallback_ids == []
    words = _words_on_line(result.pdf, "DevOps")
    names = [w for _x, w in words]
    assert "Docker" not in names and names[-2:] == ["Git,", "Kafka"]
    # Kafka starts right after "Git," where Docker was, not at the old end.
    git_x = next(x for x, w in words if w == "Git,")
    kafka_x = next(x for x, w in words if w == "Kafka")
    assert kafka_x - git_x < 25


def test_docx_change_that_cannot_be_placed_is_left_out_not_fatal(tmp_path):
    # One bad change used to fail the whole save (and every retry after it).
    import server

    document = Document()
    for text in ("SKILLS", "SQL, Python", "EDUCATION", "B.Tech, VTU"):
        document.add_paragraph(text)
    source = tmp_path / "resume.docx"
    document.save(source)
    good = change(
        section="skills", action="remove_text", original_text="SQL", content=""
    )
    bad = change(
        section="skills", action="remove_text", original_text="Rust", content=""
    )
    destination = tmp_path / "edited.docx"
    unplaced = server._apply_docx_changes_that_fit(source, destination, [bad, good])
    assert unplaced == [bad["change_id"]]
    texts = [p.text for p in Document(str(destination)).paragraphs]
    assert "Python" in texts and "SQL, Python" not in texts

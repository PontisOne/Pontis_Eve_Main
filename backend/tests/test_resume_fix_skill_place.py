"""A new skill joins the group it belongs to, never the top of the list."""

from __future__ import annotations

from docx import Document

from app.documents.docx_editor import apply_changes
from app.resume_fix.skill_place import best_group

GROUPS = [
    ("Languages", "Python, Java"),
    ("Cloud & DevOps", "AWS, Docker"),
    ("Databases", "PostgreSQL"),
    ("Tools", "Git, Jira"),
]


def test_a_skill_joins_its_family_group():
    assert best_group("Kubernetes", GROUPS) == 1
    assert best_group("MongoDB", GROUPS) == 2
    assert best_group("TypeScript", GROUPS) == 0
    # Unknown skills go to the catch-all group, else the last one.
    assert best_group("Figma", GROUPS) == 3
    assert best_group("Figma", GROUPS[:2]) == 1
    assert best_group("Kubernetes", []) is None


def test_word_resume_gets_the_skill_in_its_group(tmp_path):
    source = tmp_path / "cv.docx"
    document = Document()
    document.add_paragraph("Skills")
    for name, text in GROUPS:
        document.add_paragraph(f"{name}: {text}")
    document.add_paragraph("Experience")
    document.add_paragraph("Backend Engineer, Acme Pay")
    document.save(str(source))
    out = tmp_path / "out.docx"

    apply_changes(
        source,
        out,
        [{"section": "skills", "action": "add_skill", "content": "Kubernetes"}],
    )

    texts = [p.text for p in Document(str(out)).paragraphs]
    assert texts[:5] == [
        "Skills",
        "Languages: Python, Java",
        "Cloud & DevOps: AWS, Docker, Kubernetes",
        "Databases: PostgreSQL",
        "Tools: Git, Jira",
    ]


def test_a_plain_word_skills_line_gains_the_skill_at_its_end(tmp_path):
    source = tmp_path / "cv.docx"
    document = Document()
    document.add_paragraph("Skills")
    document.add_paragraph("Python, FastAPI, Redis")
    document.add_paragraph("Experience")
    document.save(str(source))
    out = tmp_path / "out.docx"

    apply_changes(
        source, out, [{"section": "skills", "action": "add_skill", "content": "Docker"}]
    )

    assert [p.text for p in Document(str(out)).paragraphs][:2] == [
        "Skills",
        "Python, FastAPI, Redis, Docker",
    ]

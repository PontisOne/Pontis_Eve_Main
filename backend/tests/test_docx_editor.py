from docx import Document

from app.documents.docx_editor import apply_changes, locate_sections


def test_docx_editor_inserts_styled_content_without_rebuilding_document(tmp_path):
    source = tmp_path / "original.docx"
    output = tmp_path / "updated.docx"
    document = Document()
    document.add_heading("Skills", level=1)
    paragraph = document.add_paragraph("Python")
    paragraph.style = "List Bullet"
    document.add_heading("Projects", level=1)
    document.add_paragraph("Existing project")
    document.sections[0].header.paragraphs[0].text = "Candidate header"
    document.save(source)

    loaded = Document(source)
    assert set(locate_sections(loaded)) == {"skills", "projects"}
    apply_changes(source, output, [{"section": "skills", "content": "Django"}])

    assert source.read_bytes() != output.read_bytes()
    updated = Document(output)
    assert "Django" in [paragraph.text for paragraph in updated.paragraphs]
    assert "Existing project" in [paragraph.text for paragraph in updated.paragraphs]
    assert updated.sections[0].header.paragraphs[0].text == "Candidate header"


def test_docx_editor_targets_one_work_entry_and_rejects_ambiguous_target(tmp_path):
    source = tmp_path / "original.docx"
    output = tmp_path / "updated.docx"
    document = Document()
    document.add_heading("Work Experience", level=1)
    first = document.add_paragraph("Acme Corp - Engineer")
    first.style = "List Bullet"
    document.add_paragraph("Globex - Engineer", style="List Bullet")
    document.add_heading("Projects", level=1)
    document.add_paragraph("Existing project")
    document.save(source)

    apply_changes(source, output, [{
        "section": "work_experience", "action": "add_detail",
        "target_entry": None, "target_entry_identifier": "Acme Corp",
        "content": "Built Django APIs", "candidate_evidence": "candidate confirmed",
        "requires_approval": True,
    }])
    updated = Document(output)
    texts = [paragraph.text for paragraph in updated.paragraphs]
    assert texts.index("Built Django APIs") > texts.index("Acme Corp - Engineer")
    assert "Globex - Engineer" in texts

    ambiguous = tmp_path / "ambiguous.docx"
    try:
        apply_changes(source, ambiguous, [{
            "section": "work_experience", "action": "add_detail",
            "target_entry": None, "target_entry_identifier": "Engineer",
            "content": "Ambiguous", "candidate_evidence": "candidate confirmed",
            "requires_approval": True,
        }])
    except ValueError as exc:
        assert "ambiguous" in str(exc).lower()
    else:
        raise AssertionError("ambiguous target must not be edited")


def _detail(identifier, content):
    return {
        "section": "work_experience", "action": "add_detail",
        "target_entry": None, "target_entry_identifier": identifier,
        "content": content, "candidate_evidence": "candidate confirmed",
        "requires_approval": True,
    }


def test_new_experience_line_goes_after_the_roles_second_bullet(tmp_path):
    source = tmp_path / "original.docx"
    document = Document()
    document.add_heading("Work Experience", level=1)
    document.add_paragraph("Acme Corp - Engineer")
    for text in ("Built APIs", "Led releases", "Wrote tests"):
        document.add_paragraph(text, style="List Bullet")
    document.add_paragraph("Globex - Intern")
    document.add_paragraph("Fixed bugs", style="List Bullet")
    document.add_heading("Education", level=1)
    document.add_paragraph("B.Tech, VTU")
    document.save(source)

    output = tmp_path / "updated.docx"
    apply_changes(source, output, [
        _detail("Acme Corp", "Shipped Docker images"),
        _detail("Globex", "Used Docker locally"),
    ])
    paragraphs = Document(output).paragraphs
    texts = [paragraph.text for paragraph in paragraphs]
    assert texts[texts.index("Acme Corp - Engineer"):] [:5] == [
        "Acme Corp - Engineer", "Built APIs", "Led releases",
        "Shipped Docker images", "Wrote tests",
    ]
    # A role with fewer bullets gets it after its last one.
    assert texts[texts.index("Globex - Intern"):][:3] == [
        "Globex - Intern", "Fixed bugs", "Used Docker locally",
    ]
    added = paragraphs[texts.index("Shipped Docker images")]
    assert added.style.name == "List Bullet"

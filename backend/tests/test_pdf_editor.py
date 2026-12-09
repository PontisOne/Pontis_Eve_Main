import io
import uuid

import pypdf
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app.documents.pdf_editor import PdfEditError, apply_continuation_page


def _source(path):
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=letter)
    pdf.drawString(54, 740, "Original resume content")
    pdf.showPage()
    pdf.save()
    path.write_bytes(output.getvalue())


def _change(content):
    return {"change_id": str(uuid.uuid4()), "section": "skills", "action": "add_skill", "content": content, "candidate_evidence": "Candidate confirmed this skill.", "requires_approval": True}


def test_continuation_preserves_original_pages_and_appends_content(tmp_path):
    source = tmp_path / "original.pdf"
    output = tmp_path / "edited.pdf"
    _source(source)
    original_hash = source.read_bytes()
    change = _change("Django")
    result, ids = apply_continuation_page(source, output, [change])
    assert result == output
    assert source.read_bytes() == original_hash
    reader = pypdf.PdfReader(output)
    assert len(reader.pages) == 2
    assert "Original resume content" in (reader.pages[0].extract_text() or "")
    assert "Django" in (reader.pages[1].extract_text() or "")
    assert ids == [change["change_id"]]


def test_applied_change_is_not_repeated(tmp_path):
    source = tmp_path / "original.pdf"
    output = tmp_path / "edited.pdf"
    _source(source)
    change = _change("Django")
    apply_continuation_page(source, output, [change])
    try:
        apply_continuation_page(output, tmp_path / "retry.pdf", [change], applied_ids={change["change_id"]})
    except PdfEditError as exc:
        assert "no new" in str(exc).lower()
    else:
        raise AssertionError("duplicate change should not create another artifact")

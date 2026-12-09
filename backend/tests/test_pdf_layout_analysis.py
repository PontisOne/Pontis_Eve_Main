import io

import pytest
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app.documents.pdf_extractor import PdfExtractionError, extract_pdf
from app.documents.pdf_layout_analyzer import analyze_pdf
from app.documents.pdf_section_mapper import find_entry, map_sections


def _pdf(*, columns=False, pages=1):
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=letter)
    for page in range(pages):
        pdf.setFont("Helvetica-Bold", 16)
        pdf.drawString(54, 740, "Candidate Resume")
        pdf.setFont("Helvetica-Bold", 11)
        pdf.drawString(54, 700, "PROFESSIONAL EXPERIENCE")
        pdf.setFont("Helvetica", 10)
        pdf.drawString(54, 680, "Acme Corp - Engineer")
        pdf.drawString(54, 662, "Built APIs and maintained services")
        if columns:
            pdf.drawString(330, 700, "SKILLS")
            pdf.drawString(330, 680, "Python, Django")
        pdf.showPage()
    pdf.save()
    return output.getvalue()


def test_extracts_words_boxes_fonts_and_pages():
    extracted = extract_pdf(_pdf(pages=2))
    assert extracted["page_count"] == 2
    assert extracted["text_layer_available"] is True
    assert extracted["pages"][0]["words"][0]["bbox"]
    assert extracted["pages"][0]["blocks"][0]["lines"][0]["spans"][0]["size"]


def test_analyzes_headings_columns_whitespace_and_entries():
    extracted = extract_pdf(_pdf(columns=True))
    analysis = analyze_pdf(extracted)
    assert analysis["pages"][0]["columns"] == 2
    assert any(item["section"] == "work_experience" for item in analysis["pages"][0]["headings"])
    assert analysis["pages"][0]["whitespace_regions"]
    assert map_sections(extracted, analysis)[0]["page"] == 1
    assert find_entry(extracted, "work_experience", "Acme Corp")


def test_malformed_pdf_is_rejected():
    with pytest.raises(PdfExtractionError):
        extract_pdf(b"not a pdf")

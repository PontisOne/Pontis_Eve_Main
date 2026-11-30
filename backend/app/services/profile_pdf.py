from __future__ import annotations

import html
import io
import json
import re
import textwrap
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from skill_normalization import canonical_skill_key

try:  # pragma: no cover - optional dependency
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.pdfgen import canvas as reportlab_canvas
    from reportlab.platypus import (
        KeepTogether,
        ListFlowable,
        ListItem,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    REPORTLAB_AVAILABLE = True
except Exception:  # pragma: no cover - fallback path
    colors = None
    letter = (612.0, 792.0)
    ParagraphStyle = getSampleStyleSheet = inch = KeepTogether = ListFlowable = None
    ListItem = Paragraph = SimpleDocTemplate = Spacer = Table = None
    TableStyle = reportlab_canvas = None
    REPORTLAB_AVAILABLE = False

_parse_raw_data_impl: Callable[[Any], dict] | None = None
_sort_experience_for_display_impl: Callable[[Any], list[dict]] | None = None
_is_open_ended_experience_value_impl: Callable[[Any], bool] | None = None
_normalize_projects_impl: Callable[[Any], list[dict]] | None = None


def configure_pdf_dependencies(
    *,
    parse_raw_data: Callable[[Any], dict],
    sort_experience_for_display: Callable[[Any], list[dict]],
    is_open_ended_experience_value: Callable[[Any], bool],
    normalize_projects: Callable[[Any], list[dict]],
) -> None:
    global _parse_raw_data_impl
    global _sort_experience_for_display_impl
    global _is_open_ended_experience_value_impl
    global _normalize_projects_impl
    _parse_raw_data_impl = parse_raw_data
    _sort_experience_for_display_impl = sort_experience_for_display
    _is_open_ended_experience_value_impl = is_open_ended_experience_value
    _normalize_projects_impl = normalize_projects


def _parse_raw_data(raw_data: Any) -> dict:
    if _parse_raw_data_impl is None:
        raise RuntimeError("PDF dependencies have not been configured")
    return _parse_raw_data_impl(raw_data)


def _sort_experience_for_display(experience: Any) -> list[dict]:
    if _sort_experience_for_display_impl is None:
        raise RuntimeError("PDF dependencies have not been configured")
    return _sort_experience_for_display_impl(experience)


def _is_open_ended_experience_value(value: Any) -> bool:
    if _is_open_ended_experience_value_impl is None:
        raise RuntimeError("PDF dependencies have not been configured")
    return _is_open_ended_experience_value_impl(value)


def _normalize_projects(items: Any) -> list[dict]:
    if _normalize_projects_impl is None:
        raise RuntimeError("PDF dependencies have not been configured")
    return _normalize_projects_impl(items)


def _repair_known_pdf_mojibake(text: str) -> str:
    """Repair only unmistakable UTF-8-as-Latin-1 artifacts at the PDF edge."""
    # Stored candidate content is otherwise left untouched. These markers are
    # produced when punctuation has been decoded with the wrong encoding.
    if not any(
        marker in text
        for marker in (
            "\u251c\u00e2",
            "\u251c\u00e9",
            "\u251c\u00f3\u20ac",
            "\u251c\u00f3\u20ac\u00a7",
        )
    ):
        return text
    repaired = text
    # Older saved values can contain two successive bad decodes in addition to
    # the original UTF-8 punctuation, so allow the bounded third repair pass.
    for _ in range(3):
        candidate = None
        for legacy_encoding in ("latin-1", "cp1252"):
            try:
                candidate = repaired.encode(legacy_encoding).decode("utf-8")
                break
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
        if candidate is None:
            break
        if candidate == repaired:
            break
        repaired = candidate
    return repaired


def _pdf_safe_text(value: Any) -> str:
    dash_translation = str.maketrans(
        {
            "\u2010": "-",  # hyphen
            "\u2011": "-",  # non-breaking hyphen
            "\u2012": "-",  # figure dash
            "\u2013": "-",  # en dash
            "\u2014": "-",  # em dash
            "\u2212": "-",  # minus sign
            "\ufe58": "-",  # small em dash
            "\ufe63": "-",  # small hyphen-minus
            "\uff0d": "-",  # fullwidth hyphen-minus
        }
    )
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return _repair_known_pdf_mojibake(value).strip().translate(dash_translation)
    if isinstance(value, list):
        return ", ".join(_pdf_safe_text(item) for item in value if _pdf_safe_text(item))
    if isinstance(value, dict):
        parts = []
        for key in (
            "title",
            "degree",
            "company",
            "institution",
            "name",
            "value",
            "description",
        ):
            cleaned = _pdf_safe_text(value.get(key))
            if cleaned:
                parts.append(cleaned)
        return (
            " - ".join(parts)
            if parts
            else json.dumps(value, ensure_ascii=True, default=str)
        )
    return str(value).strip()


def _pdf_filename(candidate_name: str, candidate_id: str) -> str:
    base = _pdf_safe_text(candidate_name) or f"candidate_{candidate_id}"
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._-")
    if not base:
        base = f"candidate_{candidate_id}"
    if base.lower().endswith(".pdf"):
        return base
    if not base.lower().endswith("_profile"):
        base += "_profile"
    return f"{base}.pdf"


def _candidate_profile_social_links(profile: dict) -> list[tuple[str, str]]:
    raw_data = _parse_raw_data(profile.get("raw_data"))
    sources = [profile]
    if raw_data:
        sources.append(raw_data)

    label_map = [
        ("linkedin_url", "LinkedIn"),
        ("linkedin", "LinkedIn"),
        ("github_url", "GitHub"),
        ("github", "GitHub"),
        ("portfolio_url", "Portfolio"),
        ("portfolio", "Portfolio"),
        ("website_url", "Website"),
        ("website", "Website"),
        ("personal_website", "Website"),
        ("twitter_url", "X"),
        ("x_url", "X"),
        ("instagram_url", "Instagram"),
        ("facebook_url", "Facebook"),
    ]

    links: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add_link(label: str, url: Any) -> None:
        cleaned = _pdf_safe_text(url)
        if not cleaned:
            return
        normalized = cleaned.lower()
        if normalized in seen:
            return
        seen.add(normalized)
        links.append((label, cleaned))

    for source in sources:
        for field, label in label_map:
            value = source.get(field)
            if isinstance(value, str):
                add_link(label, value)

        social_links = (
            source.get("social_links")
            or source.get("socialLinks")
            or source.get("links")
        )
        if isinstance(social_links, list):
            for item in social_links:
                if isinstance(item, str):
                    add_link("Link", item)
                elif isinstance(item, dict):
                    add_link(
                        _pdf_safe_text(
                            item.get("label") or item.get("name") or item.get("type")
                        )
                        or "Link",
                        item.get("url")
                        or item.get("href")
                        or item.get("link")
                        or item.get("value"),
                    )

    return links


# Noisy/conversational skill entries that must never appear in the resume PDF.
_NOISY_SKILL_PATTERNS = re.compile(
    "^(?:some\\s+more\\s+skills?|more\\s+skills?|additional\\s+"
    "skills?|other\\s+skills?|skills?\\s+include|i\\s+(?:also\\"
    "s+)?(?:know|have|use)|voice\\s+intake|resume\\s+processi"
    "ng)\\b",
    re.IGNORECASE,
)


def _candidate_profile_pdf_skills(profile: dict) -> list[str]:
    """Return all explicit, deduplicated skill values used by the resume PDF.

    Resume imports have used several shapes over time (a flat ``skills`` list,
    category-specific lists, and the raw parser payload).  The download must
    not silently omit a skill merely because it was stored in one of those
    older shapes.  This intentionally reads only explicit skill fields; it
    never mines prose, job titles, certificates, or education.
    """
    raw_skills: list[Any] = []
    category_keys = (
        "keySkills",
        "key_skills",
        "skills",
        "technical_skills",
        "programming_languages",
        "languages",
        "frameworks",
        "libraries",
        "databases",
        "tools",
        "platforms",
        "tools_and_platforms",
        "apis",
        "backend_skills",
        "testing",
        "testing_skills",
        "other_technical_skills",
    )
    for source in (
        profile,
        _parse_raw_data(profile.get("raw_data")),
        _parse_raw_data(profile.get("parsed_resume_json")),
    ):
        if not isinstance(source, dict):
            continue
        for key in category_keys:
            value = source.get(key)
            if isinstance(value, (list, tuple, set)):
                raw_skills.extend(value)
            elif isinstance(value, str):
                raw_skills.extend(
                    part.strip()
                    for part in re.split(r"[,;|\\n]", value)
                    if part.strip()
                )
    seen: set[str] = set()
    result: list[str] = []
    for skill in raw_skills:
        text = _pdf_safe_text(skill).strip()
        if not text:
            continue
        if _NOISY_SKILL_PATTERNS.match(text):
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def _candidate_profile_pdf_skill_groups(profile: dict) -> list[tuple[str, list[str]]]:
    """Organize explicit skills into compact, ATS-readable Core Skills rows."""
    groups: dict[str, list[str]] = {}
    labels = {
        "programming_languages": "Programming Languages",
        "languages": "Programming Languages",
        "frameworks": "Frameworks & Libraries",
        "libraries": "Frameworks & Libraries",
        "databases": "Databases",
        "tools": "Tools & Platforms",
        "platforms": "Tools & Platforms",
        "tools_and_platforms": "Tools & Platforms",
        "apis": "APIs & Backend",
        "backend_skills": "APIs & Backend",
        "testing": "Testing",
        "testing_skills": "Testing",
        "technical_skills": "Other Technical Skills",
        "other_technical_skills": "Other Technical Skills",
    }
    sources = (
        profile,
        _parse_raw_data(profile.get("raw_data")),
        _parse_raw_data(profile.get("parsed_resume_json")),
    )
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key, label in labels.items():
            values = source.get(key)
            if isinstance(values, str):
                values = re.split(r"[,;|\\n]", values)
            if not isinstance(values, (list, tuple, set)):
                continue
            groups.setdefault(label, []).extend(values)

    categorized = {
        canonical_skill_key(skill)
        for values in groups.values()
        for skill in values
        if _pdf_safe_text(skill)
    }
    fallback = [
        skill
        for skill in _candidate_profile_pdf_skills(profile)
        if canonical_skill_key(skill) not in categorized
    ]
    if fallback:
        groups.setdefault("Other Technical Skills", []).extend(fallback)

    result: list[tuple[str, list[str]]] = []
    seen: set[str] = set()
    order = (
        "Programming Languages",
        "Frameworks & Libraries",
        "Databases",
        "Tools & Platforms",
        "APIs & Backend",
        "Testing",
        "Other Technical Skills",
    )
    for label in order:
        values = groups.get(label, [])
        cleaned: list[str] = []
        for value in values:
            skill = _pdf_safe_text(value).strip()
            key = canonical_skill_key(skill)
            if (
                not skill
                or _NOISY_SKILL_PATTERNS.match(skill)
                or not key
                or key in seen
            ):
                continue
            seen.add(key)
            cleaned.append(skill)
        if cleaned:
            result.append((label, cleaned))
    return result


def _ats_clean_description(description: Any) -> list[str]:
    """Return plain, display-deduplicated responsibility text for one bullet list."""
    values = description if isinstance(description, (list, tuple)) else [description]
    raw_sentences: list[str] = []
    for value in values:
        if isinstance(value, (list, tuple)):
            raw_sentences.extend(_ats_clean_description(value))
            continue
        text = _pdf_safe_text(value)
        if not text:
            continue
        # Source bullet markers are deliberately removed: ListFlowable owns
        # the one and only visual marker and its hanging indent.
        for line in re.split(r"\r?\n+", text):
            line = re.sub(r"^\s*(?:[•*\-]+|\d+[.)])\s*", "", line).strip()
            if line:
                raw_sentences.extend(re.split(r"(?<=[.!?])\s+(?=[A-Z])", line))
    seen: set[str] = set()
    bullets: list[str] = []
    for sentence in raw_sentences:
        cleaned = re.sub(r"\s+", " ", sentence).strip().strip("•*- \t").rstrip(".")
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        bullets.append(cleaned)
    return bullets


def _format_pdf_date(value: Any) -> str:
    """Format a date value for display in the resume PDF.

    Converts raw ISO dates (2023-11-01) or timestamps to 'Nov 2023' format.
    Passes through already-human-readable strings (e.g. 'Present', '2022 - Present').
    """
    text = _pdf_safe_text(value).strip()
    if not text:
        return ""
    # Already human-readable (contains letters or slash-separated years)
    if re.search(r"[A-Za-z]", text):
        return text
    # ISO date: YYYY-MM-DD or YYYY/MM/DD
    m = re.match(r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})$", text)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=UTC)
            return dt.strftime("%b %Y")
        except ValueError:
            pass
    # YYYY-MM only
    m2 = re.match(r"^(\d{4})[/-](\d{1,2})$", text)
    if m2:
        try:
            dt = datetime(int(m2.group(1)), int(m2.group(2)), 1, tzinfo=UTC)
            return dt.strftime("%b %Y")
        except ValueError:
            pass
    return text


def _format_pdf_date_range(item: dict) -> str:
    """Build a human-readable date range string for an experience/education item."""
    # Prefer the pre-built 'dates' field if it looks human-readable
    dates = _pdf_safe_text(item.get("dates") or item.get("duration") or "")
    if dates and re.search(r"[A-Za-z]", dates):
        return dates
    # Build from start_date / end_date
    start = _format_pdf_date(item.get("start_date") or item.get("startDate") or "")
    end_raw = item.get("end_date") or item.get("endDate") or ""
    end = (
        "Present"
        if _is_open_ended_experience_value(end_raw)
        else _format_pdf_date(end_raw)
    )
    if start and end:
        return f"{start} - {end}"
    if start:
        return start
    # Fall back to raw dates field
    return dates


def _candidate_profile_header(profile: dict) -> list[Paragraph]:
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "CandidateProfileTitle",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=22,
        leading=26,
        textColor=colors.HexColor("#17365D"),
        spaceAfter=6,
    )
    subtitle_style = ParagraphStyle(
        "CandidateProfileSubtitle",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=10.5,
        leading=14,
        textColor=colors.HexColor("#4A4A48"),
        spaceAfter=6,
    )

    def p(text: Any, style=subtitle_style) -> Paragraph:
        clean = _pdf_safe_text(text)
        if not clean:
            clean = " "
        return Paragraph(html.escape(clean).replace("\n", "<br/>"), style)

    story: list[Paragraph] = [
        p(profile.get("name") or "Candidate Profile", title_style)
    ]
    role = _pdf_safe_text(profile.get("headline") or profile.get("current_role"))
    if role:
        story.append(
            p(
                role,
                ParagraphStyle(
                    "CandidateProfileRole",
                    parent=subtitle_style,
                    fontName="Helvetica-Bold",
                    textColor=colors.HexColor("#333333"),
                    spaceAfter=4,
                ),
            )
        )

    contact_bits = [profile.get("location"), profile.get("email"), profile.get("phone")]
    contact_line = " | ".join(
        _pdf_safe_text(bit) for bit in contact_bits if _pdf_safe_text(bit)
    )
    if contact_line:
        story.append(p(contact_line))

    social_links = _candidate_profile_social_links(profile)
    if social_links:
        story.append(
            p(
                " | ".join(f"{label}: {url}" for label, url in social_links),
                ParagraphStyle(
                    "CandidateProfileSocial",
                    parent=subtitle_style,
                    textColor=colors.HexColor("#5A5A57"),
                    spaceAfter=10,
                ),
            )
        )
    elif story:
        story[-1].style.spaceAfter = 10

    story.append(
        Table(
            [[""]],
            colWidths=[6.55 * inch],
            rowHeights=[0.8],
            style=TableStyle(
                [
                    ("LINEABOVE", (0, 0), (-1, -1), 1, colors.HexColor("#2F75B5")),
                ]
            ),
        )
    )

    return story


def _pdf_story_from_profile(profile: dict) -> list:
    """Build an ATS-friendly single-column resume story for ReportLab."""
    styles = getSampleStyleSheet()
    # Section heading: bold, uppercase-style, with a thin rule via spaceBefore
    section_style = ParagraphStyle(
        "ATSSection",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=11,
        leading=14,
        textColor=colors.HexColor("#2F75B5"),
        spaceBefore=14,
        spaceAfter=4,
        borderPadding=(0, 0, 2, 0),
    )
    body_style = ParagraphStyle(
        "ATSBody",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=10,
        leading=14,
        textColor=colors.HexColor("#1A1A1A"),
    )
    job_title_style = ParagraphStyle(
        "ATSJobTitle",
        parent=body_style,
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=13,
        spaceAfter=1,
    )
    meta_style = ParagraphStyle(
        "ATSMeta",
        parent=body_style,
        fontName="Helvetica",
        fontSize=9,
        leading=12,
        textColor=colors.HexColor("#444444"),
        spaceAfter=3,
    )
    bullet_style = ParagraphStyle(
        "ATSBullet",
        parent=body_style,
        leftIndent=14,
        firstLineIndent=0,
        spaceAfter=2,
    )
    skill_label_style = ParagraphStyle(
        "ATSSkillLabel",
        parent=body_style,
        fontName="Helvetica-Bold",
        fontSize=9,
        leading=12,
        textColor=colors.HexColor("#17365D"),
    )
    skill_value_style = ParagraphStyle(
        "ATSSkillValue", parent=body_style, fontSize=9, leading=12
    )

    def p(text: Any, style=body_style) -> Paragraph:
        clean = _pdf_safe_text(text)
        if not clean:
            clean = " "
        return Paragraph(html.escape(clean).replace("\n", "<br/>"), style)

    def bullet_list(items: list[str]) -> list:
        cleaned = [_pdf_safe_text(i) for i in items if _pdf_safe_text(i)]
        if not cleaned:
            return []
        return [
            ListFlowable(
                [ListItem(p(i, bullet_style), leftIndent=6) for i in cleaned],
                bulletType="bullet",
                leftIndent=14,
                bulletFontName="Helvetica",
                bulletFontSize=8,
                bulletOffsetY=2,
            )
        ]

    story: list = []
    story.extend(_candidate_profile_header(profile))

    def add_section(title: str, body: list) -> None:
        if not body:
            return
        story.append(p(title.upper(), section_style))
        story.extend(body)
        story.append(Spacer(1, 0.08 * inch))

    # --- Summary ---
    summary = _pdf_safe_text(profile.get("bio") or profile.get("summary"))
    if summary:
        add_section("Professional Summary", [p(summary)])

    # --- Core Skills ---
    skill_groups = _candidate_profile_pdf_skill_groups(profile)
    if skill_groups:
        rows = [
            [p(label, skill_label_style), p(", ".join(skills), skill_value_style)]
            for label, skills in skill_groups
        ]
        skills_table = Table(rows, colWidths=[1.45 * inch, 5.1 * inch], hAlign="LEFT")
        skills_table.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 0), (-1, -1), 1),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                ]
            )
        )
        add_section("Core Skills", [skills_table])

    # --- Professional Experience ---
    experience = _sort_experience_for_display(
        profile.get("experience") or profile.get("work_experience") or []
    )
    if experience:
        exp_blocks: list = []
        for item in experience:
            if not isinstance(item, dict):
                continue
            job_title = _pdf_safe_text(item.get("title"))
            company = _pdf_safe_text(item.get("company"))
            location = _pdf_safe_text(item.get("location"))
            dates = _format_pdf_date_range(item)
            if not job_title and not company:
                continue
            # Meta line: Company | Location | Dates
            meta_parts = [part for part in [company, location, dates] if part]
            block: list = [p(job_title, job_title_style)]
            if meta_parts:
                block.append(p(" | ".join(meta_parts), meta_style))
            bullets = _ats_clean_description(
                [
                    item.get("description") or item.get("summary"),
                    item.get("responsibilities"),
                ]
            )
            if bullets:
                block.extend(bullet_list(bullets))
            exp_blocks.append(KeepTogether(block))
            exp_blocks.append(Spacer(1, 0.06 * inch))
        add_section("Professional Experience", exp_blocks)

    # --- Education ---
    education = profile.get("education") or []
    if education:
        edu_blocks: list = []
        for item in education:
            if not isinstance(item, dict):
                continue
            degree = _pdf_safe_text(item.get("degree"))
            institution = _pdf_safe_text(item.get("institution"))
            dates = _format_pdf_date_range(item)
            if not degree and not institution:
                continue
            block = [p(degree or institution, job_title_style)]
            meta_parts = [
                part for part in [institution if degree else "", dates] if part
            ]
            if meta_parts:
                block.append(p(" | ".join(meta_parts), meta_style))
            edu_blocks.append(KeepTogether(block))
            edu_blocks.append(Spacer(1, 0.04 * inch))
        add_section("Education", edu_blocks)

    # --- Projects ---
    projects = _normalize_projects(
        profile.get("projects")
        or _parse_raw_data(profile.get("raw_data")).get("projects")
    )
    if projects:
        project_blocks: list = []
        for item in projects:
            title = _pdf_safe_text(item.get("title"))
            if not title:
                continue
            block = [p(title, job_title_style)]
            project_bullets = _ats_clean_description(
                [
                    item.get("description") or item.get("summary"),
                    item.get("responsibilities"),
                    item.get("outcomes"),
                ]
            )
            if project_bullets:
                block.extend(bullet_list(project_bullets))
            technologies = [
                skill
                for skill in item.get("technologies") or []
                if _pdf_safe_text(skill)
            ]
            if technologies:
                block.append(
                    p(
                        "Technologies: "
                        + ", ".join(_pdf_safe_text(skill) for skill in technologies),
                        meta_style,
                    )
                )
            project_blocks.append(KeepTogether(block))
            project_blocks.append(Spacer(1, 0.04 * inch))
        add_section("Projects", project_blocks)

    # --- Certifications ---
    certifications = profile.get("certifications") or []
    if certifications:
        add_section(
            "Certifications",
            bullet_list(
                [_pdf_safe_text(c) for c in certifications if _pdf_safe_text(c)]
            ),
        )

    return story


def _build_candidate_profile_pdf(profile: dict) -> bytes:
    if not REPORTLAB_AVAILABLE:
        return _build_candidate_profile_pdf_fallback(profile)

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        leftMargin=0.72 * inch,
        rightMargin=0.72 * inch,
        topMargin=0.72 * inch,
        bottomMargin=0.72 * inch,
        title=f"{_pdf_safe_text(profile.get('name')) or 'Candidate'} Profile",
        author="Eve",
    )

    class ResumeCanvas(reportlab_canvas.Canvas):
        """Add footer page numbers only when the resume naturally spans pages."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_page_states = []

        def showPage(self):
            self._saved_page_states.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            page_count = len(self._saved_page_states)
            for state in self._saved_page_states:
                self.__dict__.update(state)
                if page_count > 1:
                    self.setFillColor(colors.HexColor("#9A9A98"))
                    self.setFont("Helvetica", 8)
                    self.drawRightString(
                        doc.pagesize[0] - doc.rightMargin,
                        0.42 * inch,
                        f"Page {self._pageNumber}",
                    )
                super().showPage()
            super().save()

    doc.build(_pdf_story_from_profile(profile), canvasmaker=ResumeCanvas)
    buffer.seek(0)
    return buffer.getvalue()


def _candidate_profile_pdf_blocks(profile: dict) -> list[dict]:
    """Build ATS-friendly text blocks for the fallback (non-ReportLab) PDF renderer."""
    blocks: list[dict] = []

    def add(
        text: Any,
        *,
        size: int = 10,
        bold: bool = False,
        indent: int = 0,
        after: float = 0.0,
    ) -> None:
        clean = _pdf_safe_text(text)
        if clean:
            blocks.append(
                {
                    "text": clean,
                    "size": size,
                    "bold": bold,
                    "indent": indent,
                    "after": after,
                }
            )

    add(profile.get("name") or "Resume", size=20, bold=True, after=4)

    role = _pdf_safe_text(profile.get("headline") or profile.get("current_role"))
    if role:
        add(role, size=10, bold=True, after=2)

    contact_bits = [profile.get("location"), profile.get("email"), profile.get("phone")]
    contact_line = " | ".join(
        _pdf_safe_text(bit) for bit in contact_bits if _pdf_safe_text(bit)
    )
    if contact_line:
        add(contact_line, size=10, after=3)

    social_links = _candidate_profile_social_links(profile)
    if social_links:
        add(
            " | ".join(f"{label}: {url}" for label, url in social_links),
            size=9,
            after=5,
        )

    summary = _pdf_safe_text(profile.get("bio") or profile.get("summary"))
    if summary:
        add("PROFESSIONAL SUMMARY", size=11, bold=True, after=2)
        add(summary, size=10, after=4)

    skill_groups = _candidate_profile_pdf_skill_groups(profile)
    if skill_groups:
        add("CORE SKILLS", size=11, bold=True, after=2)
        for label, skills in skill_groups:
            add(f"{label}: {', '.join(skills)}", size=10, after=1)
        blocks.append({"blank": True, "after": 3})

    experience = _sort_experience_for_display(
        profile.get("experience") or profile.get("work_experience") or []
    )
    if experience:
        add("PROFESSIONAL EXPERIENCE", size=11, bold=True, after=2)
        for item in experience:
            if not isinstance(item, dict):
                continue
            job_title = _pdf_safe_text(item.get("title"))
            company = _pdf_safe_text(item.get("company"))
            location = _pdf_safe_text(item.get("location"))
            dates = _format_pdf_date_range(item)
            if not job_title and not company:
                continue
            add(job_title or company, size=10, bold=True, after=1)
            meta_parts = [part for part in [company, location, dates] if part]
            if meta_parts:
                add(" | ".join(meta_parts), size=9, after=1)
            for bullet in _ats_clean_description(
                [
                    item.get("description") or item.get("summary"),
                    item.get("responsibilities"),
                ]
            ):
                add(f"- {bullet}", size=10, indent=12, after=1)
            blocks.append({"blank": True, "after": 3})
        blocks.append({"blank": True, "after": 2})

    education = profile.get("education") or []
    if education:
        add("EDUCATION", size=11, bold=True, after=2)
        for item in education:
            if not isinstance(item, dict):
                continue
            degree = _pdf_safe_text(item.get("degree"))
            institution = _pdf_safe_text(item.get("institution"))
            dates = _format_pdf_date_range(item)
            if not degree and not institution:
                continue
            add(degree or institution, size=10, bold=True, after=1)
            meta_parts = [
                part for part in [institution if degree else "", dates] if part
            ]
            if meta_parts:
                add(" | ".join(meta_parts), size=9, after=2)
        blocks.append({"blank": True, "after": 2})

    certifications = profile.get("certifications") or []
    if certifications:
        add("CERTIFICATIONS", size=11, bold=True, after=2)
        for cert in certifications:
            add(f"- {_pdf_safe_text(cert)}", size=10, indent=12, after=1)
        blocks.append({"blank": True, "after": 4})

    return blocks


def _build_candidate_profile_pdf_fallback(profile: dict) -> bytes:
    page_width, page_height = letter
    left_margin = 54
    right_margin = 54
    top_margin = 54
    bottom_margin = 54
    usable_width = page_width - left_margin - right_margin

    def escape_pdf_text(value: str) -> str:
        cleaned = value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        return cleaned.encode("latin-1", "replace").decode("latin-1")

    def font_name(is_bold: bool) -> str:
        return "Helvetica-Bold" if is_bold else "Helvetica"

    def wrap_text(text: str, size: int, indent: int) -> list[str]:
        available = max(120.0, usable_width - indent)
        max_chars = max(18, int(available / max(size * 0.52, 1)))
        paragraphs = text.splitlines() or [text]
        wrapped: list[str] = []
        for paragraph in paragraphs:
            if not paragraph.strip():
                wrapped.append("")
                continue
            wrapped.extend(
                textwrap.wrap(
                    paragraph,
                    width=max_chars,
                    break_long_words=False,
                    break_on_hyphens=False,
                )
                or [paragraph]
            )
        return wrapped

    blocks = _candidate_profile_pdf_blocks(profile)
    pages: list[list[str]] = []
    commands: list[str] = []
    current_y = page_height - top_margin

    def flush_page() -> None:
        nonlocal commands, current_y
        if commands:
            pages.append(commands)
        commands = []
        current_y = page_height - top_margin

    for block in blocks:
        if block.get("blank"):
            current_y -= float(block.get("after") or 12)
            continue

        text = _pdf_safe_text(block.get("text"))
        size = int(block.get("size") or 10)
        indent = int(block.get("indent") or 0)
        bold = bool(block.get("bold"))
        after = float(block.get("after") or 0)
        line_height = max(size * 1.35, 12)
        for line in wrap_text(text, size, indent):
            if current_y < bottom_margin + line_height:
                flush_page()
            commands.append(
                f"BT /{font_name(bold)} {size} Tf {left_margin + indent} "
                f"{current_y:.2f} Td ({escape_pdf_text(line)}) Tj ET"
            )
            current_y -= line_height
        current_y -= after

    if commands or not pages:
        pages.append(commands)

    objects: list[tuple[int, str]] = []
    total_pages = len(pages)
    page_ids = [5 + index for index in range(total_pages)]
    content_ids = [5 + total_pages + index for index in range(total_pages)]

    objects.append((1, "<< /Type /Catalog /Pages 2 0 R >>"))
    objects.append(
        (
            2,
            (
                f"<< /Type /Pages /Kids "
                f"[{' '.join(f'{page_id} 0 R' for page_id in page_ids)}] "
                f"/Count {total_pages} >>"
            ),
        )
    )
    objects.append((3, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"))
    objects.append((4, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>"))

    for page_id, content_id, page_commands in zip(
        page_ids, content_ids, pages, strict=True
    ):
        content = "\n".join(page_commands)
        content_bytes = content.encode("latin-1", "replace")
        stream = f"<< /Length {len(content_bytes)} >>\nstream\n{content}\nendstream"
        page_obj = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_width} {page_height}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        )
        objects.append((page_id, page_obj))
        objects.append((content_id, stream))

    objects.sort(key=lambda item: item[0])

    header = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
    parts = [header]
    offsets = {0: 0}
    position = len(header)
    for obj_id, body in objects:
        chunk = f"{obj_id} 0 obj\n{body}\nendobj\n".encode("latin-1", "replace")
        offsets[obj_id] = position
        parts.append(chunk)
        position += len(chunk)

    max_id = max(offsets)
    xref_offset = position
    xref_lines = [f"xref\n0 {max_id + 1}\n", "0000000000 65535 f \n"]
    for obj_id in range(1, max_id + 1):
        xref_lines.append(f"{offsets.get(obj_id, 0):010d} 00000 n \n")
    trailer = (
        f"trailer\n<< /Size {max_id + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n"
    )
    parts.append("".join(xref_lines).encode("latin-1"))
    parts.append(trailer.encode("latin-1"))
    return b"".join(parts)

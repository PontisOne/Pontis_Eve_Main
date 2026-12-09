"""Conservative heading detection for resume documents."""

from __future__ import annotations

import re

SECTION_ALIASES = {
    "summary": ("summary", "professional summary", "profile", "objective"),
    "skills": ("skills", "technical skills", "core competencies", "technologies"),
    "work_experience": ("experience", "work experience", "professional experience", "employment history"),
    "projects": ("projects", "selected projects", "personal projects"),
    "education": ("education", "academic background"),
    "certifications": ("certifications", "certificates", "licenses"),
}


def normalize_heading(value: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", value.casefold()).strip()


def section_for_heading(value: str) -> str | None:
    heading = normalize_heading(value)
    for section, aliases in SECTION_ALIASES.items():
        if heading in aliases:
            return section
    return None

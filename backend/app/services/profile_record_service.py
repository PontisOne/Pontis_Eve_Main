"""Read-only profile-record lookup and duplicate detection."""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from app.services.profile_normalization_service import _normalize_profile_key


def same_education_level(
    existing: dict, incoming: dict, education_level: Callable[[Any], str | None]
) -> bool:
    return bool(
        education_level(existing.get("degree"))
        and education_level(existing.get("degree"))
        == education_level(incoming.get("degree"))
    )


def existing_profile_list(
    candidate: dict,
    field: str,
    parse_raw_data: Callable[[Any], dict],
) -> list:
    """Read a list field from its canonical profile source."""
    direct = candidate.get(field)
    if isinstance(direct, list) and direct:
        return direct
    prefs = candidate.get("_prefs_row") or {}
    if isinstance(prefs, dict) and isinstance(prefs.get(field), list):
        return prefs[field]
    raw = parse_raw_data(candidate.get("raw_data"))
    aliases = {
        "preferred_locations": ("preferred_locations", "location_preferences"),
        "preferred_industries": ("preferred_industries", "target_industries"),
    }
    for key in aliases.get(field, (field,)):
        value = raw.get(key)
        if isinstance(value, list):
            return value
    return []


def duplicate_profile_record(
    candidate: dict,
    field: str,
    incoming: dict,
    education_level: Callable[[Any], str | None],
) -> tuple[int, dict] | None:
    """Find an existing record that the candidate may be updating."""
    records = candidate.get(field) or []
    for index, row in enumerate(records):
        if not isinstance(row, dict):
            continue
        if field == "education" and same_education_level(row, incoming, education_level):
            return index, row
        if field == "work_experience":
            existing_company = _normalize_profile_key(row.get("company"))
            incoming_company = _normalize_profile_key(incoming.get("company"))
            existing_title = _normalize_profile_key(row.get("title"))
            incoming_title = _normalize_profile_key(incoming.get("title"))
            same_company = bool(
                existing_company and incoming_company and existing_company == incoming_company
            )
            same_title = bool(existing_title and incoming_title and existing_title == incoming_title)
            if same_company or (same_title and not incoming_company):
                return index, row
        if field == "projects" and _normalize_profile_key(row.get("title")) == _normalize_profile_key(incoming.get("title")):
            return index, row
    return None


def profile_edit_matches(
    candidate: dict,
    value: str,
    parse_raw_data: Callable[[Any], dict],
    candidate_certification_sources: Callable[[dict], list[str]],
) -> dict[str, list[dict]]:
    """Find a supplied value in editable profile and resume-backed sections."""
    needle = _normalize_profile_key(value)
    if not needle:
        return {}
    compact_needle = re.sub(r"[^a-z0-9]", "", needle)
    raw = parse_raw_data(candidate.get("raw_data"))
    parsed = parse_raw_data(candidate.get("parsed_resume_json"))
    sources = {
        "Education": candidate.get("education") or [],
        "Work Experience": candidate.get("work_experience") or [],
        "Projects": raw.get("projects") or parsed.get("projects") or [],
        "Skills": candidate.get("skills") or [],
        "Certifications": candidate_certification_sources(candidate),
        "Preferences": [
            raw.get(key)
            for key in (
                "preferred_roles", "preferred_locations", "preferred_industries",
                "employment_types", "remote_preference", "expected_salary",
                "notice_period", "additional_information",
            )
        ],
    }
    matches: dict[str, list[dict]] = {}
    for section, records in sources.items():
        if not isinstance(records, list):
            records = [records]
        for index, record in enumerate(records):
            text_value = json.dumps(record, sort_keys=True) if isinstance(record, dict) else str(record or "")
            normalized_text = _normalize_profile_key(text_value)
            compact_text = re.sub(r"[^a-z0-9]", "", normalized_text)
            if needle in normalized_text or (
                compact_needle and compact_needle in compact_text
            ):
                matches.setdefault(section, []).append({"index": index, "record": record})
    return matches

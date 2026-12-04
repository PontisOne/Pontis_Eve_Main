from __future__ import annotations

from dataclasses import dataclass
from contextlib import asynccontextmanager
import json
import math
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from sqlalchemy import text as _sql_text

from app.services.profile_normalization_service import (
    _CONCATENATED_SKILL_ALIASES,
    _EMPLOYMENT_TYPE_ALIASES,
    _classify_role_and_employment_preferences,
    _normalize_availability_value,
    _normalize_certifications,
    _normalize_opportunity_type,
    _normalize_preferred_roles,
    _normalize_profile_key,
    _normalize_profile_text,
    _normalize_projects,
    _parse_raw_data,
    _normalize_skills,
    _sanitize_profile_field_mapping,
    clean_text,
)
from app.services.profile_record_service import (
    existing_profile_list as _profile_existing_profile_list,
    same_education_level as _profile_same_education_level,
)
from app.services.work_history_interpretation_service import (
    _dedupe_experience_description,
    _experience_match_score,
    _experience_text_matches,
    _is_open_ended_experience_value,
    _parse_experience_date,
    _parse_experience_window,
    _synthesized_experience_dates,
)
from app.services import profile_record_service as _profile_record_service
from location_matching import country_code


def merge_certifications(existing: Any, new_items: Any) -> list[str]:
    """Merge certification lists using the canonical normalization rules."""
    existing_items = existing if isinstance(existing, list) else []
    new_values = new_items if isinstance(new_items, list) else []
    return _normalize_certifications([*existing_items, *new_values])


def merge_skills(
    existing: Any, new_items: Any, certifications: Any = None
) -> list[str]:
    """Merge skill lists using canonical normalization and deduplication."""
    return _normalize_skills([existing, new_items], certifications=certifications)


@dataclass(frozen=True)
class ProfileMergeDependencies:
    sanitize_profile_field_mapping: Callable[[dict], dict]
    is_actual_job_role: Callable[[Any], bool]
    is_actual_location: Callable[[Any], bool]
    merge_skills: Callable[..., list]
    merge_work_experience: Callable[..., list]
    merge_education: Callable[..., list]


def merge_resume_into_existing_profile(
    existing: dict,
    parsed: dict,
    dependencies: ProfileMergeDependencies,
) -> dict:
    """Merge a freshly parsed resume into an existing candidate profile.

    Identity fields remain authoritative from the existing profile. Scalar
    fields are enriched only when empty, and collection fields are merged in
    their existing order using the established normalization helpers.
    """
    merged = dict(existing)
    parsed = dependencies.sanitize_profile_field_mapping(parsed)

    if merged.get("current_role") and not dependencies.is_actual_job_role(
        merged.get("current_role")
    ):
        merged["current_role"] = ""
    if merged.get("location") and not dependencies.is_actual_location(
        merged.get("location")
    ):
        merged["location"] = ""

    merged["name"] = existing.get("name") or ""
    merged["email"] = existing.get("email") or ""
    merged["phone"] = existing.get("phone") or parsed.get("phone") or ""

    for field, parsed_key in (
        ("current_role", "current_role"),
        ("current_role", "headline"),
        ("current_company", "current_company"),
        ("location", "location"),
        ("summary", "bio"),
        ("summary", "summary"),
    ):
        if (
            field == "current_role"
            and parsed_key == "headline"
            and not dependencies.is_actual_job_role(parsed.get(parsed_key))
        ):
            continue
        if not merged.get(field) and parsed.get(parsed_key):
            merged[field] = parsed[parsed_key]

    if (
        merged.get("experience_years") is None
        and parsed.get("experience_years") is not None
    ):
        try:
            merged["experience_years"] = float(parsed["experience_years"])
        except (TypeError, ValueError):
            pass

    merged["skills"] = dependencies.merge_skills(
        existing.get("skills") or [], parsed.get("skills") or []
    )
    merged["work_experience"] = dependencies.merge_work_experience(
        existing.get("work_experience") or [], parsed.get("work_experience") or []
    )
    merged["education"] = dependencies.merge_education(
        existing.get("education") or [], parsed.get("education") or []
    )
    return merged


@dataclass(frozen=True)
class CandidateProfileMergeDependencies:
    """Runtime collaborators for merge and preference persistence.

    The defaults are pure service-owned helpers so the merge service remains
    usable outside the application composition root.  Server compatibility
    wrappers provide the mutable application collaborators explicitly at call
    time, preserving the historical monkeypatch seam without a global registry.
    """

    sanitize_profile_field_mapping: Callable[[dict], dict] = _sanitize_profile_field_mapping
    is_actual_job_role: Callable[[Any], bool] = lambda value: bool(value)
    is_actual_location: Callable[[Any], bool] = lambda value: bool(value)
    classify_role_and_employment_preferences: Callable[..., dict] = _classify_role_and_employment_preferences
    normalize_opportunity_type: Callable[[Any], str | None] = _normalize_opportunity_type
    candidate_certification_sources: Callable[..., list[str]] = lambda _candidate, extra=None: _normalize_certifications(extra or [])
    clean_str: Callable[[Any], str] = clean_text
    normalize_availability_value: Callable[[Any], str] = _normalize_availability_value
    merge_skills: Callable[..., list] = lambda existing, new, certifications=None: _normalize_skills([existing, new], certifications=certifications)
    normalize_preferred_roles: Callable[[Any], list[str]] = _normalize_preferred_roles
    session_local: Callable[..., Any] | None = None
    sql_text: Callable[[str], Any] = _sql_text
    employment_type_aliases: dict[str, str] = None

    def __post_init__(self) -> None:
        if self.employment_type_aliases is None:
            object.__setattr__(self, "employment_type_aliases", _EMPLOYMENT_TYPE_ALIASES)


_OWNED_MERGE_FUNCTIONS = {
    "_merge_list", "_merge_experience_field", "_merge_work_experience",
    "_merge_projects", "_projects_explicitly_named_in_work_experience",
    "_merge_education", "_education_level", "_same_education_level",
    "_existing_profile_list", "_duplicate_profile_record", "_duplicate_profile_update",
    "_is_more_specific_role", "_format_years_of_experience", "_summary_natural_join",
    "_summary_clause_tokens", "_summary_clause_is_redundant", "_append_summary_clause",
    "_sanitize_summary_role", "_sanitize_summary_focus", "_summary_skills",
    "_preferred_roles_phrase", "_build_merged_candidate_summary",
    "_merge_voice_into_profile", "_normalize_preference_list", "_normalize_employment_types",
    "_availability_to_notice_period", "_preference_session", "_profile_update_transaction",
    "_upsert_candidate_preferences",
}


def merge_voice_into_profile(existing: dict, voice: dict, dependencies: CandidateProfileMergeDependencies) -> dict:
    return _merge_voice_into_profile(existing, voice, dependencies)


async def upsert_candidate_preferences(candidate_id: str, voice: dict, db: Any = None, dependencies: CandidateProfileMergeDependencies | None = None) -> None:
    return await _upsert_candidate_preferences(candidate_id, voice, db, dependencies or CandidateProfileMergeDependencies())


def preference_session(existing_db: Any = None, dependencies: CandidateProfileMergeDependencies | None = None):
    return _preference_session(existing_db, dependencies or CandidateProfileMergeDependencies())


def profile_update_transaction(db: Any, dependencies: CandidateProfileMergeDependencies | None = None):
    return _profile_update_transaction(db, dependencies or CandidateProfileMergeDependencies())


def call_merge_helper(name: str, *args: Any, dependencies: CandidateProfileMergeDependencies, **kwargs: Any) -> Any:
    if name == "_merge_list":
        return _merge_list(*args, **kwargs)
    if name == "_merge_experience_field":
        return _merge_experience_field(*args, **kwargs)
    if name == "_merge_work_experience":
        return _merge_work_experience(*args, **kwargs)
    if name == "_merge_projects":
        return _merge_projects(*args, **kwargs)
    if name == "_merge_education":
        return _merge_education(*args, **kwargs)
    if name == "_same_education_level":
        return _same_education_level(*args, **kwargs)
    if name == "_existing_profile_list":
        return _existing_profile_list(*args, **kwargs)
    if name == "_duplicate_profile_record":
        return _duplicate_profile_record(*args, **kwargs)
    if name == "_duplicate_profile_update":
        return _duplicate_profile_update(*args, **kwargs)
    if name == "_build_merged_candidate_summary":
        return _build_merged_candidate_summary(*args, **kwargs)
    if name == "_merge_voice_into_profile":
        return _merge_voice_into_profile(*args, dependencies=dependencies, **kwargs)
    if name in {"_normalize_preference_list", "_normalize_employment_types", "_availability_to_notice_period"}:
        return {
            "_normalize_preference_list": _normalize_preference_list,
            "_normalize_employment_types": _normalize_employment_types,
            "_availability_to_notice_period": _availability_to_notice_period,
        }[name](*args, **kwargs)
    helper = {
        "_merge_experience_field": _merge_experience_field,
        "_education_level": _education_level,
        "_is_more_specific_role": _is_more_specific_role,
        "_format_years_of_experience": _format_years_of_experience,
        "_summary_natural_join": _summary_natural_join,
        "_summary_clause_tokens": _summary_clause_tokens,
        "_summary_clause_is_redundant": _summary_clause_is_redundant,
        "_append_summary_clause": _append_summary_clause,
        "_sanitize_summary_role": _sanitize_summary_role,
        "_sanitize_summary_focus": _sanitize_summary_focus,
        "_summary_skills": _summary_skills,
        "_preferred_roles_phrase": _preferred_roles_phrase,
    }.get(name)
    if helper is None:
        raise ValueError(f"Unknown candidate profile merge helper: {name}")
    return helper(*args, **kwargs)
def _merge_list(existing: list, new_items: list) -> list:
    """Generic merge with case-insensitive dedup for strings; always append dicts."""
    if not new_items:
        return existing
    merged = list(existing)
    seen = {str(x).lower() for x in existing if not isinstance(x, dict)}
    for item in new_items:
        if isinstance(item, dict):
            merged.append(item)
        elif str(item).lower() not in seen:
            merged.append(item)
            seen.add(str(item).lower())
    return merged


def _merge_experience_field(target: dict, source: dict, field: str) -> None:
    existing_value = _normalize_profile_text(target.get(field))
    new_value = _normalize_profile_text(source.get(field))
    if not new_value:
        return

    if field in {"start_date", "startDate"}:
        if (
            existing_value
            and _parse_experience_date(existing_value, "start") is not None
        ):
            return
        if _parse_experience_date(new_value, "start") is not None:
            target[field] = new_value
        return

    if field in {"end_date", "endDate"}:
        if existing_value:
            existing_is_present = _is_open_ended_experience_value(existing_value)
            new_is_present = _is_open_ended_experience_value(new_value)
            existing_parsed = _parse_experience_date(existing_value, "end")
            new_parsed = _parse_experience_date(new_value, "end")
            if existing_is_present and new_parsed is not None:
                target[field] = new_value
                return
            if existing_is_present and not new_is_present:
                return
            if existing_parsed is not None:
                return
        if (
            _is_open_ended_experience_value(new_value)
            or _parse_experience_date(new_value, "end") is not None
        ):
            target[field] = new_value
        return

    if field in {"dates", "duration"}:
        if not existing_value:
            start, end, open_ended = _parse_experience_window(source)
            if start is not None or end is not None or open_ended or new_value:
                target[field] = new_value
        return

    if not existing_value:
        target[field] = new_value
        return

    if field in {"title", "company"} and _experience_text_matches(
        existing_value, new_value
    ):
        if (
            len(new_value) > len(existing_value)
            and existing_value.lower() in new_value.lower()
        ):
            target[field] = new_value
        return

    if field in {"description", "summary"}:
        if _normalize_profile_key(existing_value) == _normalize_profile_key(new_value):
            target[field] = _dedupe_experience_description(existing_value)
            return
        target[field] = _dedupe_experience_description(f"{existing_value} {new_value}")


def _merge_work_experience(existing: list, new_items: list) -> list:
    """Canonicalize and merge work history without re-appending saved jobs."""
    # Process the persisted records as well as the incoming records through the
    # same matcher.  Previously this copied ``existing`` verbatim and only
    # deduplicated against ``new_items``; once a duplicate reached storage, later
    # Voice Intake/profile saves preserved it forever.
    existing_items = existing if isinstance(existing, list) else []
    new_values = new_items if isinstance(new_items, list) else []
    merged: list[dict] = []
    for item in [*existing_items, *new_values]:
        if not isinstance(item, dict):
            continue
        item = dict(item)
        # Keep the canonical shape tolerant of common user date forms.  Empty
        # values are intentionally left empty so a partial extraction cannot
        # erase a previously valid period.
        for field in ("start_date", "startDate", "end_date", "endDate"):
            value = _normalize_profile_text(item.get(field))
            if _is_open_ended_experience_value(value):
                item[field] = "Present"

        match_index = None
        best_score = -1
        for idx, existing_item in enumerate(merged):
            score = _experience_match_score(existing_item, item)
            if score > best_score:
                best_score = score
                match_index = idx
        if best_score < 0:
            match_index = None

        if match_index is None:
            next_item = dict(item)
            derived_dates = _synthesized_experience_dates(next_item)
            if derived_dates:
                next_item["dates"] = derived_dates
            merged.append(next_item)
            continue

        target = merged[match_index]
        for field in (
            "title",
            "company",
            "dates",
            "duration",
            "start_date",
            "startDate",
            "end_date",
            "endDate",
            "description",
            "summary",
            "location",
        ):
            _merge_experience_field(target, item, field)

        derived_dates = _synthesized_experience_dates(target)
        if derived_dates:
            target["dates"] = derived_dates

    for entry in merged:
        for field in ("description", "summary"):
            if field in entry:
                entry[field] = _dedupe_experience_description(entry[field])
    return merged


def _merge_projects(existing: Any, incoming: Any) -> list[dict]:
    """Merge candidate-provided project records without duplicating titles."""
    current = _normalize_projects(existing)
    incoming_records = _normalize_projects(incoming)
    merged = _normalize_projects([*current, *incoming_records])
    # _normalize_projects preserves the first duplicate record. Merge incoming
    # non-empty fields without allowing a partial/empty object to erase fields
    # already present on the canonical project.
    by_title = {_normalize_profile_key(item.get("title")): item for item in merged}
    for item in incoming_records:
        target = by_title.get(_normalize_profile_key(item.get("title")))
        if not target:
            continue
        incoming_description = _normalize_profile_text(item.get("description"))
        existing_description = _normalize_profile_text(target.get("description"))
        if incoming_description and not existing_description:
            target["description"] = incoming_description
        elif (
            incoming_description
            and incoming_description.casefold() not in existing_description.casefold()
        ):
            target["description"] = (
                f"{existing_description} {incoming_description}"
                if existing_description
                else incoming_description
            )
        if item.get("technologies"):
            target["technologies"] = list(
                dict.fromkeys(
                    [*(target.get("technologies") or []), *item["technologies"]]
                )
            )
    return merged


def _projects_explicitly_named_in_work_experience(items: Any) -> list[dict]:
    """Promote only explicitly named projects embedded in a work record.

    A generic responsibility remains work experience.  This deliberately
    requires ``Project: Name`` / ``project named Name`` so no project identity
    is invented from a task description.
    """
    projects: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        description = _normalize_profile_text(
            item.get("description") or item.get("summary") or ""
        )
        match = re.search(
            r"\bproject\s*(?::\s*|named\s+)([\w][\w ._/#&\-]{1,80})", description, re.I
        )
        if not match:
            continue
        name = match.group(1).strip(" .;:-")
        # Stop before an ordinary sentence clause while retaining meaningful
        # product names such as "Order Management API".
        name = re.split(
            r"\s+(?:where|which|that|using|with|and\s+(?:i|we)\b)",
            name,
            maxsplit=1,
            flags=re.I,
        )[0].strip()
        if not name:
            continue
        technologies = [
            canonical
            for alias, canonical in _CONCATENATED_SKILL_ALIASES
            if re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", description, re.I)
        ]
        record = {
            "project_name": name,
            "role": _normalize_profile_text(item.get("title") or item.get("role")),
            "description": description,
            "responsibilities": [description],
            "technologies": technologies,
        }
        projects.append(record)
    return _normalize_projects(projects)


def _merge_education(existing: Any, new_items: Any) -> list:
    """Merge education lists, deduplicating by normalized degree + institution."""
    existing_items = existing if isinstance(existing, list) else []
    new_values = new_items if isinstance(new_items, list) else []
    if not new_values:
        return [dict(e) for e in existing_items if isinstance(e, dict)]

    def _education_key(entry: dict) -> str:
        degree = _normalize_profile_key(
            entry.get("degree") or entry.get("field_of_study") or ""
        )
        institution = _normalize_profile_key(
            entry.get("institution") or entry.get("school") or ""
        )
        return f"{institution}|{degree}"

    def _merge_education_entry(target: dict, source: dict) -> dict:
        merged_entry = dict(target)
        for field in (
            "degree",
            "institution",
            "dates",
            "duration",
            "start_date",
            "startDate",
            "end_date",
            "endDate",
            "field_of_study",
            "location",
            "description",
            "cgpa",
            "CGPA",
            "gpa",
            "GPA",
            "percentage",
            "percent",
            "grade",
            "score",
        ):
            existing_value = _normalize_profile_text(merged_entry.get(field))
            new_value = _normalize_profile_text(source.get(field))
            if not existing_value and new_value:
                merged_entry[field] = new_value
        return merged_entry

    merged = [dict(e) for e in existing_items if isinstance(e, dict)]
    index_by_key: dict[str, int] = {}
    for idx, entry in enumerate(merged):
        index_by_key[_education_key(entry)] = idx

    for item in new_values:
        if not isinstance(item, dict):
            continue
        key = _education_key(item)
        if key in index_by_key:
            idx = index_by_key[key]
            merged[idx] = _merge_education_entry(merged[idx], item)
            continue
        merged.append(dict(item))
        index_by_key[key] = len(merged) - 1

    return merged


def _education_level(value: Any) -> str:
    """Return the broad degree level used to prevent duplicate degrees."""
    text = re.sub(r"[^a-z0-9]+", " ", _normalize_profile_key(value)).strip()
    if re.search(r"\b(?:bachelor|bachelors|btech|b tech|b e|bsc|b sc|ba|bca)\b", text):
        return "bachelor"
    if re.search(r"\b(?:master|masters|mtech|m tech|m e|msc|m sc|ma|mba|mca)\b", text):
        return "master"
    if re.search(r"\b(?:phd|ph d|doctorate)\b", text):
        return "doctorate"
    return text


def _same_education_level(existing: dict, incoming: dict) -> bool:
    return _profile_record_service.same_education_level(
        existing, incoming, _education_level
    )


def _existing_profile_list(candidate: dict, field: str) -> list:
    return _profile_record_service.existing_profile_list(
        candidate, field, _parse_raw_data
    )


def _duplicate_profile_record(
    candidate: dict, field: str, incoming: dict
) -> tuple[int, dict] | None:
    return _profile_record_service.duplicate_profile_record(
        candidate, field, incoming, _education_level
    )


def _duplicate_profile_update(
    candidate: dict, updates: dict | None
) -> tuple[str, str] | None:
    """Return (section, existing identity) when an update may duplicate data."""
    if not isinstance(updates, dict) or updates.get("profile_deletions"):
        return None
    labels = {
        "skills": "skills",
        "certifications": "certifications",
        "preferred_roles": "preferred roles",
        "preferred_locations": "preferred locations",
        "preferred_industries": "preferred industries",
        "employment_types": "employment preferences",
    }
    for field, label in labels.items():
        incoming = updates.get(field)
        if not isinstance(incoming, list):
            continue
        existing = _existing_profile_list(candidate, field)
        existing_by_key = {
            _normalize_profile_key(item): str(item)
            for item in existing
            if _normalize_profile_key(item)
        }
        for item in incoming:
            key = _normalize_profile_key(item)
            if key and key in existing_by_key:
                return label, existing_by_key[key]
    for field, label in (
        ("work_experience", "work experience"),
        ("education", "education"),
        ("projects", "projects"),
    ):
        for incoming in updates.get(field) or []:
            if not isinstance(incoming, dict):
                continue
            duplicate = _duplicate_profile_record(candidate, field, incoming)
            if duplicate:
                _, row = duplicate
                identity = (
                    row.get("company")
                    or row.get("title")
                    or row.get("degree")
                    or row.get("institution")
                    or label
                )
                return label, str(identity)
    return None


def _is_more_specific_role(existing_role: str, voice_role: str) -> bool:
    """
    Return True if voice_role appears to be a more specific version of existing_role.
    Heuristic: voice role is longer and contains the existing role words.
    """
    if not voice_role or not existing_role:
        return False
    existing_words = set(existing_role.lower().split())
    voice_words = set(voice_role.lower().split())
    # Voice role must contain all words from existing role and add at least one more
    return existing_words.issubset(voice_words) and len(voice_words) > len(
        existing_words
    )


def _format_years_of_experience(value: Any) -> str:
    try:
        years = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(years) or years < 0:
        return ""
    total_months = round(years * 12)
    whole_years, months = divmod(total_months, 12)
    parts = []
    if whole_years:
        parts.append(f"{whole_years} year{'s' if whole_years != 1 else ''}")
    if months:
        parts.append(f"{months} month{'s' if months != 1 else ''}")
    return f"{' '.join(parts) or '0 months'} of experience"


def _summary_natural_join(items: list[str]) -> str:
    cleaned = [
        _normalize_profile_text(item) for item in items if _normalize_profile_text(item)
    ]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    if len(cleaned) == 2:
        return f"{cleaned[0]} and {cleaned[1]}"
    return ", ".join(cleaned[:-1]) + f", and {cleaned[-1]}"


def _summary_clause_tokens(text: str) -> set[str]:
    tokens = {
        token
        for token in re.findall(r"[a-z0-9+#.]+", _normalize_profile_key(text))
        if token
        and token
        not in {
            "a",
            "an",
            "and",
            "as",
            "for",
            "in",
            "is",
            "looking",
            "of",
            "on",
            "open",
            "roles",
            "the",
            "to",
            "with",
            "within",
            "work",
            "role",
            "target",
            "targeting",
        }
    }
    return tokens


def _summary_clause_is_redundant(existing_clauses: list[str], clause: str) -> bool:
    cleaned = _normalize_profile_text(clause).rstrip(".")
    if not cleaned:
        return True
    clause_key = _normalize_profile_key(cleaned)
    clause_tokens = _summary_clause_tokens(cleaned)
    for existing in existing_clauses:
        existing_key = _normalize_profile_key(existing)
        if not existing_key:
            continue
        if (
            clause_key == existing_key
            or clause_key in existing_key
            or existing_key in clause_key
        ):
            return True
        existing_tokens = _summary_clause_tokens(existing)
        if clause_tokens and existing_tokens:
            overlap = clause_tokens & existing_tokens
            smaller = min(len(clause_tokens), len(existing_tokens))
            if smaller and len(overlap) >= max(2, smaller - 1):
                return True
    return False


def _append_summary_clause(
    existing_clauses: list[str], clause: str, seen: set[str]
) -> None:
    cleaned = _normalize_profile_text(clause).rstrip(".")
    if not cleaned:
        return
    key = _normalize_profile_key(cleaned)
    if (
        not key
        or key in seen
        or _summary_clause_is_redundant(existing_clauses, cleaned)
    ):
        return
    existing_clauses.append(cleaned)
    seen.add(key)


def _sanitize_summary_role(value: Any) -> str:
    text = _normalize_profile_text(value)
    if not text:
        return ""
    text = re.sub(r"\s+(?:at|@)\s+[^,;|]+$", "", text, flags=re.I)
    text = re.sub(r"\s*\([^)]*\)$", "", text).strip(" -|,")
    return text.strip()


def _sanitize_summary_focus(value: Any) -> str:
    text = _normalize_profile_text(value)
    if not text:
        return ""
    text = re.sub(
        r"\b\d+(?:\.\d+)?\s*(?:\+)?\s*(?:years?|months?)\b(?:\s+of\s+experience)?",
        "",
        text,
        flags=re.I,
    )
    text = re.sub(r"\s{2,}", " ", text).strip(" ,;:-")
    return text


def _summary_skills(
    existing_skills: Any, voice_skills: Any = None, limit: int = 4
) -> list[str]:
    selected: list[str] = []
    seen: set[str] = set()
    for source in (existing_skills, voice_skills or []):
        if not isinstance(source, list):
            continue
        for skill in source:
            cleaned = _normalize_profile_text(skill)
            if not cleaned:
                continue
            key = _normalize_profile_key(cleaned)
            if key in seen:
                continue
            seen.add(key)
            selected.append(cleaned)
            if len(selected) >= limit:
                return selected
    return selected


def _preferred_roles_phrase(roles: Any) -> str:
    normalized = _normalize_preferred_roles(roles)
    if not normalized:
        return ""
    return _summary_natural_join(normalized)


def _build_merged_candidate_summary(existing: dict, voice: dict) -> str:
    """
    Build a concise summary from the merged profile so the final summary keeps
    resume information and appends newly learned Voice Intake details.
    """
    clauses: list[str] = []
    seen: set[str] = set()

    current_role = _sanitize_summary_role(
        existing.get("current_role") or existing.get("headline")
    )
    voice_current_role = _sanitize_summary_role(voice.get("current_role"))
    voice_current_company = _normalize_profile_text(voice.get("current_company"))
    has_explicit_voice_current_job = bool(voice_current_role and voice_current_company)
    profile_skills = _summary_skills(
        existing.get("skills") or [], voice.get("skills") or []
    )
    intro_bits: list[str] = []
    if current_role:
        if has_explicit_voice_current_job:
            intro_bits.append(f"{current_role} at {voice_current_company}")
        else:
            intro_bits.append(current_role)
    if has_explicit_voice_current_job:
        years_of_experience = _format_years_of_experience(
            existing.get("experience_years")
        )
        if years_of_experience:
            intro_bits.append(f"with {years_of_experience}")
    if profile_skills:
        if current_role:
            intro_bits.append(
                f"with strengths in {_summary_natural_join(profile_skills)}"
            )
        else:
            intro_bits.append(
                f"Strengths include {_summary_natural_join(profile_skills)}"
            )
    if intro_bits:
        _append_summary_clause(clauses, " ".join(intro_bits), seen)

    # When Voice Intake explicitly identifies a current employer, retain a concise
    # historical role from the resume without blending its details into that job.
    if has_explicit_voice_current_job:
        current_job_key = (
            _normalize_profile_key(current_role),
            _normalize_profile_key(voice_current_company),
        )
        for entry in existing.get("work_experience") or []:
            if not isinstance(entry, dict):
                continue
            title = _sanitize_summary_role(entry.get("title") or entry.get("role"))
            company = _normalize_profile_text(
                entry.get("company") or entry.get("company_name")
            )
            if not title or not company:
                continue
            if (
                _normalize_profile_key(title),
                _normalize_profile_key(company),
            ) == current_job_key:
                continue
            _append_summary_clause(
                clauses, f"Previous experience includes {title} at {company}", seen
            )
            break

    raw_data = _parse_raw_data(existing.get("raw_data"))
    voice_focus = _sanitize_summary_focus(
        voice.get("role_preference_bio")
        or voice.get("summary")
        or voice.get("additional_information")
        or raw_data.get("additional_information")
    )
    preferred_roles_source = (
        voice.get("preferred_roles") or raw_data.get("preferred_roles") or []
    )
    preferred_roles = _preferred_roles_phrase(preferred_roles_source)
    if voice_focus:
        _append_summary_clause(clauses, voice_focus, seen)
    if preferred_roles:
        _append_summary_clause(clauses, f"Looking for {preferred_roles} roles", seen)

    if not clauses:
        return ""

    return ". ".join(clauses).strip() + "."


def _merge_voice_into_profile(
    existing: dict,
    voice: dict,
    dependencies: CandidateProfileMergeDependencies,
) -> dict:
    """
    Safely merge voice-extracted data into existing candidate profile.
    - Fills missing fields from voice
    - Merges skills (deduped), work_experience (deduped by company+title), education (deduped)
    - Treats an explicitly stated voice current role and company as authoritative
    - Stores availability, preferred_roles, certifications, additional_information in raw_data
    """
    merged = dict(existing)
    voice = dependencies.sanitize_profile_field_mapping(voice)
    voice = dependencies.classify_role_and_employment_preferences(
        voice.get("preferred_roles"), voice.get("employment_types"), voice
    )
    explicit_opportunity_type = dependencies.normalize_opportunity_type(
        voice.get("opportunity_type")
    )
    if explicit_opportunity_type:
        merged["opportunity_type"] = explicit_opportunity_type

    # Invalid legacy scalar values should not block a later, valid voice
    # answer from filling the field. Do not alter valid existing data.
    if merged.get("current_role") and not dependencies.is_actual_job_role(
        merged.get("current_role")
    ):
        merged["current_role"] = ""
    if merged.get("location") and not dependencies.is_actual_location(merged.get("location")):
        merged["location"] = ""

    # An explicit current role/company pair from Voice Intake describes the
    # candidate's latest employment, so it takes precedence over resume scalars.
    # This is deliberately limited to the pair: other profile fields retain their
    # existing merge behavior.
    voice_role = (voice.get("current_role") or "").strip()
    voice_company = (voice.get("current_company") or "").strip()
    existing_role = (merged.get("current_role") or "").strip()
    if voice_role and voice_company:
        merged["current_role"] = voice_role
        merged["current_company"] = voice_company
    else:
        # Fill missing scalar fields when Voice Intake does not supply an explicit
        # current-job pair.
        for key in ("current_company", "location"):
            if voice.get(key) and not merged.get(key):
                merged[key] = voice[key]

    # Without a company, retain the conservative historical role behavior.
    if voice_role and not voice_company:
        if not existing_role:
            merged["current_role"] = voice_role
        elif _is_more_specific_role(existing_role, voice_role):
            merged["current_role"] = voice_role

    # Location is independent from current employment and can still fill a gap.
    if voice.get("location") and not merged.get("location"):
        merged["location"] = voice["location"]

    # experience_years: fill if missing
    if voice.get("experience_years") is not None and not merged.get("experience_years"):
        try:
            merged["experience_years"] = float(voice["experience_years"])
        except (TypeError, ValueError):
            pass

    # Store voice-only fields in raw_data (no new DB columns needed)
    existing_raw = merged.get("raw_data") or {}
    if isinstance(existing_raw, str):
        try:
            existing_raw = json.loads(existing_raw)
        except Exception:
            existing_raw = {}
    raw_data = dict(existing_raw)

    if voice.get("availability"):
        raw_data["availability"] = (
            dependencies.normalize_availability_value(voice["availability"])
            or str(voice["availability"]).strip()
        )
    if voice.get("salary_expectation"):
        raw_data["salary_expectation"] = str(voice["salary_expectation"]).strip()
    explicit_country = dependencies.clean_str(voice.get("country"))
    explicit_country_code = country_code(voice.get("country_code") or explicit_country)
    if explicit_country and explicit_country_code:
        raw_data["country"] = explicit_country
        raw_data["country_code"] = explicit_country_code
    # Keep each stated preference in raw_data as a durable fallback for older
    # candidates, while _upsert_candidate_preferences writes the canonical row.
    preference_fields = (
        "remote_preference",
        "preferred_industries",
        "employment_types",
        "preferred_locations",
        "expected_salary",
        "willing_to_relocate",
    )
    for field in preference_fields:
        value = voice.get(field)
        if value is not None and value != "" and value != []:
            raw_data[field] = value
    existing_pr = raw_data.get("preferred_roles") or []
    raw_data = dependencies.classify_role_and_employment_preferences(
        existing_pr + (voice.get("preferred_roles") or []),
        (raw_data.get("employment_types") or [])
        + (voice.get("employment_types") or []),
        raw_data,
    )
    raw_data["certifications"] = dependencies.candidate_certification_sources(
        merged,
        voice.get("certifications") or [],
    )
    if voice.get("additional_information"):
        raw_data["additional_information"] = voice["additional_information"]
    if isinstance(voice.get("hobbies"), list):
        raw_data["hobbies"] = list(
            dict.fromkeys(
                [
                    *(raw_data.get("hobbies") or raw_data.get("interests") or []),
                    *voice["hobbies"],
                ]
            )
        )
    if (
        raw_data.get("projects")
        or voice.get("projects")
        or _projects_explicitly_named_in_work_experience(voice.get("work_experience"))
    ):
        raw_data["projects"] = _merge_projects(
            raw_data.get("projects"),
            [
                *(voice.get("projects") or []),
                *_projects_explicitly_named_in_work_experience(
                    voice.get("work_experience")
                ),
            ],
        )

    # Merge lists after raw_data is normalized so certifications can be excluded
    # from the skill list when they are clearly certifications.
    merged["skills"] = dependencies.merge_skills(
        merged.get("skills") or [],
        voice.get("skills") or [],
        certifications=raw_data.get("certifications") or [],
    )
    merged["work_experience"] = _merge_work_experience(
        merged.get("work_experience") or [], voice.get("work_experience") or []
    )
    merged["education"] = _merge_education(
        merged.get("education") or [], voice.get("education") or []
    )

    merged["raw_data"] = raw_data
    merged["summary"] = _build_merged_candidate_summary(merged, voice)
    return merged


def _normalize_preference_list(values: Any) -> list[str]:
    """Normalize a preference list without manufacturing a preference."""
    if isinstance(values, str):
        values = [values]
    return _normalize_preferred_roles(values)


def _normalize_employment_types(values: Any) -> list[str]:
    """Normalize employment labels without routing them through role filtering."""
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        key = " ".join(value.casefold().split())
        canonical = _EMPLOYMENT_TYPE_ALIASES.get(key)
        if canonical is None:
            if re.search(r"\bfull\s*[- ]?time\b", key):
                canonical = "full-time"
            elif re.search(r"\bpart\s*[- ]?time\b", key):
                canonical = "part-time"
            elif re.search(r"\bcontract(?:\s+work)?\b", key):
                canonical = "contract"
            elif re.search(r"\bfreelance(?:\s+work)?\b", key):
                canonical = "freelance"
        if canonical and canonical not in seen:
            normalized.append(canonical)
            seen.add(canonical)
    return normalized


def _availability_to_notice_period(availability: Any) -> str:
    """Map the extracted availability answer onto the preferences schema."""
    if not isinstance(availability, str):
        return ""
    return availability.strip()


@asynccontextmanager
async def _preference_session(existing_db: Any = None, dependencies: CandidateProfileMergeDependencies | None = None):
    if existing_db is not None:
        yield existing_db
        return
    if dependencies is None or dependencies.session_local is None:
        raise RuntimeError("session_local is required for candidate preference persistence")
    async with dependencies.session_local() as db:
        async with db.begin():
            yield db


@asynccontextmanager
async def _profile_update_transaction(db: Any, dependencies: CandidateProfileMergeDependencies | None = None):
    """Use SQLAlchemy transaction semantics, with a narrow legacy-test fallback."""
    begin = getattr(db, "begin", None)
    if begin is None:
        yield db
        commit = getattr(db, "commit", None)
        if commit is not None:
            await commit()
        return
    async with begin():
        yield db


async def _upsert_candidate_preferences(
    candidate_id: str,
    voice: dict,
    db: Any = None,
    dependencies: CandidateProfileMergeDependencies | None = None,
) -> None:
    """
    Persist voice-derived preferences into the existing candidate_preferences table.

    This keeps the canonical preferences row aligned with the profile payload
    while remaining idempotent across repeated cumulative submissions.
    """
    dependencies = dependencies or CandidateProfileMergeDependencies()
    classified = dependencies.classify_role_and_employment_preferences(
        voice.get("preferred_roles"), voice.get("employment_types"), voice
    )
    preferred_roles = classified.get("preferred_roles", [])
    preferred_locations = _normalize_preference_list(voice.get("preferred_locations"))
    preferred_industries = _normalize_preference_list(voice.get("preferred_industries"))
    employment_types = classified.get("employment_types", [])
    remote_preference = dependencies.clean_str(voice.get("remote_preference"))
    expected_salary = dependencies.clean_str(
        voice.get("expected_salary") or voice.get("salary_expectation")
    )
    willing_to_relocate = voice.get("willing_to_relocate")
    notice_period = _availability_to_notice_period(
        voice.get("notice_period") or voice.get("availability")
    )
    if not any(
        (
            preferred_roles,
            preferred_locations,
            preferred_industries,
            employment_types,
            remote_preference,
            expected_salary,
            notice_period,
            willing_to_relocate is not None,
        )
    ):
        return

    async with _preference_session(db, dependencies) as db:
        row = await db.execute(
            dependencies.sql_text(
                "SELECT id, preferred_roles, preferred_locations, "
                "preferred_industries, "
                "employment_types, remote_preference, expected_salary, "
                "willing_to_relocate, notice_period FROM candidate_preferences "
                "WHERE candidate_id = :cid LIMIT 1"
            ),
            {"cid": candidate_id},
        )
        existing = row.mappings().fetchone()

    if existing:
        existing_classified = _classify_role_and_employment_preferences(
            existing.get("preferred_roles") or [],
            existing.get("employment_types") or [],
        )
        existing_roles = existing_classified.get("preferred_roles", [])
        merged_roles = _normalize_preferred_roles(existing_roles + preferred_roles)
        list_fields = {
            "preferred_locations": preferred_locations,
            "preferred_industries": preferred_industries,
            "employment_types": employment_types,
        }
        merged_notice_period = notice_period or (existing.get("notice_period") or "")

        set_parts = []
        params: dict[str, Any] = {"cid": candidate_id}
        if merged_roles != existing_roles:
            set_parts.append("preferred_roles = CAST(:preferred_roles AS jsonb)")
            params["preferred_roles"] = json.dumps(merged_roles)
        if merged_notice_period != (existing.get("notice_period") or ""):
            set_parts.append("notice_period = :notice_period")
            params["notice_period"] = merged_notice_period
        for field, incoming in list_fields.items():
            old = (
                existing_classified.get("employment_types", [])
                if field == "employment_types"
                else _normalize_preference_list(existing.get(field) or [])
            )
            combined = (
                _normalize_employment_types(old + incoming)
                if field == "employment_types"
                else _normalize_preference_list(old + incoming)
            )
            if combined != old:
                set_parts.append(f"{field} = CAST(:{field} AS jsonb)")
                params[field] = json.dumps(combined)
        for field, incoming in (
            ("remote_preference", remote_preference),
            ("expected_salary", expected_salary),
        ):
            if incoming and incoming != (existing.get(field) or ""):
                set_parts.append(f"{field} = :{field}")
                params[field] = incoming
        if willing_to_relocate is not None and willing_to_relocate != existing.get(
            "willing_to_relocate"
        ):
            set_parts.append("willing_to_relocate = :willing_to_relocate")
            params["willing_to_relocate"] = bool(willing_to_relocate)
        if not set_parts:
            return
        set_parts.append("updated_at = now()")
        async with _preference_session(db, dependencies) as db:
            await db.execute(
                dependencies.sql_text(
                    f"UPDATE candidate_preferences SET {', '.join(set_parts)} WHERE candidate_id = :cid"
                ),
                params,
            )
        return

    insert_params = {
        "id": str(uuid.uuid4()),
        "cid": candidate_id,
        "preferred_roles": json.dumps(preferred_roles),
        "preferred_locations": json.dumps(preferred_locations),
        "preferred_industries": json.dumps(preferred_industries),
        "employment_types": json.dumps(employment_types),
        "remote_preference": remote_preference or None,
        "expected_salary": expected_salary or None,
        "willing_to_relocate": willing_to_relocate,
        "notice_period": notice_period or None,
    }
    async with _preference_session(db, dependencies) as db:
        await db.execute(
            dependencies.sql_text(
                "\n                INSERT INTO candidate_preferences\n       "
                "             (id, candidate_id, preferred_roles, preferred"
                "_locations, preferred_industries,\n                     emp"
                "loyment_types, remote_preference, expected_salary, willing"
                "_to_relocate,\n                     notice_period, created_"
                "at, updated_at)\n                VALUES\n                   "
                " (:id, :cid, CAST(:preferred_roles AS jsonb), CAST(:prefer"
                "red_locations AS jsonb),\n                     CAST(:prefer"
                "red_industries AS jsonb), CAST(:employment_types AS jsonb)"
                ",\n                     :remote_preference, :expected_salar"
                "y, :willing_to_relocate, :notice_period, now(), now())\n   "
                "         "
            ),
            insert_params,
        )

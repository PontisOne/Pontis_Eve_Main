"""Candidate profile projection for the frontend response contract."""

from __future__ import annotations

import json
import itertools
import re
from datetime import UTC, datetime
from dataclasses import dataclass
from typing import Any, Callable

from app.profile.availability import is_start_timing
from app.profile.experience_text import dedupe_description
from app.profile.role_evidence import resume_points_for, resume_roles
from app.profile.salary import normalize as normalize_salary


_EXPERIENCE_OPEN_ENDED_MARKERS = {"present", "current", "ongoing", "now"}


def parse_raw_data(raw_data: Any) -> dict:
    """Normalize a persisted JSON/dict value to a mapping."""
    if isinstance(raw_data, dict):
        return dict(raw_data)
    if isinstance(raw_data, str):
        try:
            parsed = json.loads(raw_data)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _normalize_experience_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


_PROFILE_NON_LOCATION_VALUES = {
    "postgres",
    "postgresql",
    "mysql",
    "python",
    "java",
    "javascript",
    "typescript",
    "resume",
    "my resume",
}


def is_actual_location(value: Any) -> bool:
    """Reject legacy parser values that are clearly not locations."""
    normalized = _normalize_experience_text(value)
    if not normalized or re.fullmatch(r"\d{4}\s*[-–—]\s*(?:present|current|\d{4})", normalized, re.I):
        return False
    return normalized.casefold() not in _PROFILE_NON_LOCATION_VALUES


def _is_open_ended_experience_value(value: Any) -> bool:
    normalized = _normalize_experience_text(value).lower()
    if not normalized:
        return False
    if normalized in _EXPERIENCE_OPEN_ENDED_MARKERS:
        return True
    return bool(re.search(r"\b(?:present|current|ongoing|now)\b", normalized, re.I))


def _parse_experience_date(value: Any, role: str = "end") -> int | None:
    text = _normalize_experience_text(value)
    if not text or _is_open_ended_experience_value(text):
        return None

    if m := re.match(r"^(\d{4})$", text):
        year = int(m.group(1))
        month = 12 if role == "end" else 1
        day = 31 if role == "end" else 1
        return int(datetime(year, month, day, tzinfo=UTC).timestamp())

    for fmt in (
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%d-%m-%Y",
        "%d/%m/%Y",
        "%m-%d-%Y",
        "%m/%d/%Y",
        "%Y-%m",
        "%Y/%m",
    ):
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=UTC)
            if role == "end" and fmt in ("%Y-%m", "%Y/%m"):
                import calendar as _cal

                parsed = parsed.replace(day=_cal.monthrange(parsed.year, parsed.month)[1])
            return int(parsed.timestamp())
        except ValueError:
            continue

    for fmt in ("%B %Y", "%b %Y"):
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=UTC)
            if role == "end":
                import calendar as _cal

                parsed = parsed.replace(day=_cal.monthrange(parsed.year, parsed.month)[1])
            return int(parsed.timestamp())
        except ValueError:
            continue

    if m := re.match(r"^(\d{4})[./](\d{1,2})[./](\d{1,2})$", text):
        year, month, day = map(int, m.groups())
        return int(datetime(year, month, day, tzinfo=UTC).timestamp())

    return None


def _experience_sort_values(item: Any) -> tuple[bool, int | None, int | None]:
    if not isinstance(item, dict):
        return False, None, None

    raw_start = item.get("start_date") or item.get("startDate")
    raw_end = item.get("end_date") or item.get("endDate")
    has_explicit_end_field = "end_date" in item or "endDate" in item
    start = _parse_experience_date(raw_start, "start")
    end = _parse_experience_date(raw_end, "end")

    dates_text = _normalize_experience_text(item.get("dates") or item.get("duration") or "")
    open_ended = _is_open_ended_experience_value(raw_end)
    if not open_ended and has_explicit_end_field and not _normalize_experience_text(raw_end):
        open_ended = True

    if dates_text:
        separator = re.search(r"\s+[\u2013\u2014-]\s+", dates_text)
        if separator:
            left, right = [
                part.strip()
                for part in re.split(r"\s+[\u2013\u2014-]\s+", dates_text, maxsplit=1)
            ]
            if start is None:
                start = _parse_experience_date(left, "start")
            if right:
                if _is_open_ended_experience_value(right):
                    open_ended = True
                    end = None
                elif end is None:
                    end = _parse_experience_date(right, "end")
        else:
            if start is None:
                start = _parse_experience_date(dates_text, "start")
            if end is None and not open_ended:
                end = _parse_experience_date(dates_text, "end")
            if _is_open_ended_experience_value(dates_text):
                open_ended = True

    return open_ended, start, end


def _sort_experience_for_display(experience: Any) -> list[dict]:
    if not isinstance(experience, list):
        return []

    indexed: list[tuple[bool, int | None, int | None, int, dict]] = []
    for index, item in enumerate(experience):
        if not isinstance(item, dict):
            continue
        open_ended, start, end = _experience_sort_values(item)
        indexed.append((open_ended, start, end, index, item))

    def sort_key(entry: tuple[bool, int | None, int | None, int, dict]) -> tuple[int, int, int, int]:
        open_ended, start, end, index, _item = entry
        primary = start if start is not None else end
        secondary = end if end is not None else start
        return (0 if open_ended else 1, -(primary or 0), -(secondary or 0), index)

    indexed.sort(key=sort_key)
    return [item for *_rest, item in indexed]


sort_experience_for_display = _sort_experience_for_display


def _truncate_date_to_month(value: Any) -> str:
    """Return YYYY-MM from a YYYY-MM-DD string; pass other values through."""
    text = str(value).strip() if value is not None else ""
    match = re.match(r"^(\d{4}-\d{2})-\d{2}$", text)
    return match.group(1) if match else text


def _profile_text(value: Any) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def _profile_key(value: Any) -> str:
    return _profile_text(value).lower()


def _format_month_year_from_timestamp(value: int | None) -> str:
    if value is None:
        return ""
    return datetime.fromtimestamp(value, tz=UTC).strftime("%B %Y")


def _employment_gap_key(
    previous: dict, current: dict, previous_end: int | None, current_start: int | None
) -> str:
    parts = [
        _profile_key(previous.get("company") or previous.get("company_name") or ""),
        _profile_key(previous.get("title") or previous.get("role") or ""),
        str(previous_end or ""),
        _profile_key(current.get("company") or current.get("company_name") or ""),
        _profile_key(current.get("title") or current.get("role") or ""),
        str(current_start or ""),
    ]
    return "|".join(parts)


def _describe_experience_item(exp: dict) -> str:
    title = _profile_text(exp.get("title") or exp.get("role") or "")
    company = _profile_text(exp.get("company") or exp.get("company_name") or "")
    if title and company:
        return f"{title} at {company}"
    return title or company or "your previous role"


def detect_employment_gap(profile: dict) -> dict | None:
    """Return the latest unexplained employment gap, if one exists."""
    experience = profile.get("experience") or profile.get("work_experience") or []
    if not isinstance(experience, list) or len(experience) < 2:
        return None

    unique: list[dict] = []
    seen: set[str] = set()
    for item in sort_experience_for_display(experience):
        if not isinstance(item, dict):
            continue
        key = _profile_key(
            f"{item.get('title') or item.get('role') or ''}|"
            f"{item.get('company') or item.get('company_name') or ''}"
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)

    periods: list[dict] = []
    for index, item in enumerate(unique):
        open_ended, start, end = _experience_sort_values(item)
        if start is None:
            continue
        periods.append(
            {"item": item, "index": index, "open_ended": open_ended, "start": start, "end": end}
        )

    if len(periods) < 2:
        return None
    periods.sort(key=lambda p: (p["start"] or 0, p["end"] or p["start"] or 0))

    raw_data = parse_raw_data(profile.get("raw_data"))
    voice_intake = parse_raw_data(raw_data.get("voice_intake"))
    explained = {
        _profile_key(entry.get("gap_key"))
        for entry in (voice_intake.get("employment_gaps") or [])
        if isinstance(entry, dict) and _profile_text(entry.get("answer"))
    }

    candidates: list[dict] = []
    for previous, current in itertools.pairwise(periods):
        previous_end = previous["end"]
        current_start = current["start"]
        if previous["open_ended"] or previous_end is None or current_start is None:
            continue
        if current_start <= previous_end:
            continue
        gap_days = max(0, int((current_start - previous_end) / 86400) - 1)
        if gap_days < 30:
            continue
        previous_item = previous["item"]
        current_item = current["item"]
        gap_key = _employment_gap_key(previous_item, current_item, previous_end, current_start)
        if _profile_key(gap_key) in explained:
            continue
        candidates.append(
            {
                "gap_key": gap_key,
                "gap_days": gap_days,
                "previous": previous_item,
                "current": current_item,
                "previous_end": previous_end,
                "current_start": current_start,
            }
        )

    if not candidates:
        return None
    gap = candidates[-1]
    previous_item = gap["previous"]
    current_item = gap["current"]
    previous_end_label = _format_month_year_from_timestamp(gap["previous_end"])
    current_start_label = _format_month_year_from_timestamp(gap["current_start"])
    previous_label = _describe_experience_item(previous_item)
    current_label = _describe_experience_item(current_item)
    return {
        "gap_key": gap["gap_key"],
        "gap_days": gap["gap_days"],
        "previous_label": previous_label,
        "current_label": current_label,
        "previous_end_label": previous_end_label,
        "current_start_label": current_start_label,
        "question": (
            f"I noticed a gap between {previous_label} ending in {previous_end_label} and "
            f"{current_label} starting in {current_start_label}. What should I note for that period?"
        ),
    }


def employment_gap_answered(profile: dict) -> dict | None:
    if detect_employment_gap(profile):
        return None
    raw_data = parse_raw_data(profile.get("raw_data"))
    voice_intake = parse_raw_data(raw_data.get("voice_intake"))
    for entry in reversed(voice_intake.get("employment_gaps") or []):
        if not isinstance(entry, dict):
            continue
        answer = _profile_text(entry.get("answer"))
        if answer:
            return {
                "gap_key": _profile_text(entry.get("gap_key")),
                "question": _profile_text(entry.get("question")),
                "answer": answer,
            }
    return None


def candidate_photo_url(
    candidate: dict,
    raw_data: dict,
    *,
    resolve_photo_path: Callable[[str, Any], Any],
    build_photo_url: Callable[[str, str | None], str],
) -> str | None:
    """Project a stored candidate photo into its candidate-facing URL."""
    candidate_id = str(candidate.get("id") or candidate.get("candidate_id") or "")
    if not candidate_id:
        stored_url = candidate.get("photo_url")
        return _profile_text(stored_url) or None
    stored_url = raw_data.get("photo_url")
    if _profile_text(stored_url):
        return stored_url
    profile_url = candidate.get("photo_url")
    if _profile_text(profile_url):
        return profile_url
    stored_path = raw_data.get("photo_file_path")
    if resolve_photo_path(candidate_id, stored_path):
        return build_photo_url(candidate_id, raw_data.get("photo_version"))
    return None


@dataclass(frozen=True)
class ProfileProjectionDependencies:
    sort_experience: Callable[[Any], list]
    truncate_date_to_month: Callable[[Any], str]
    is_open_ended_experience_value: Callable[[Any], bool]
    normalize_experience_text: Callable[[Any], str]
    build_voice_intake_resume: Callable[[dict], dict | None]
    calculate_profile_strength: Callable[[dict, dict, Any], dict]
    apply_strength_override: Callable[[dict, dict], dict]
    normalize_certifications: Callable[[Any], list]
    normalize_skills: Callable[..., list]
    normalize_projects: Callable[[Any], list]
    normalize_availability: Callable[[Any], Any]
    classify_preferences: Callable[..., dict]
    public_opportunity_type: Callable[[Any], Any]
    candidate_photo_url: Callable[[dict, dict], Any]
    build_career_gap_vapi_vars: Callable[[dict], dict]
    is_actual_location: Callable[[Any], bool]


def _as_sentence(value: Any) -> str:
    text = _profile_text(value)
    if text and text[-1] not in ".!?":
        text += "."
    return text


_LEGACY_DESCRIPTION_LINES = 4


def _writer_role_description(role: dict) -> str:
    """Join the writer's scope line and bullets into the description field.

    The writer stores a role as ``scope`` plus ``bullets``; the frontend and
    the PDF render ``description``. One line per item keeps the bullets apart.
    """
    lines = [_as_sentence(role.get("scope"))]
    for bullet in role.get("bullets") or []:
        text = bullet.get("text") if isinstance(bullet, dict) else bullet
        lines.append(_as_sentence(text))
    return "\n".join(line for line in lines if line)


def _legacy_role_description(role: dict, legacy_experience: list[dict]) -> str:
    """Fall back to the resume-parsed description of the same role."""
    company = _profile_key(role.get("company"))
    title = _profile_key(role.get("title"))
    if not company:
        return ""
    matches = [
        item
        for item in legacy_experience
        if _profile_key(item.get("company")) == company
        and _profile_text(item.get("description"))
    ]
    exact = [item for item in matches if _profile_key(item.get("title")) == title]
    chosen = exact or (matches if len(matches) == 1 else [])
    if not chosen:
        return ""
    # Older voice merges stored many rewordings of the same fact. Show the
    # first few distinct facts one per line, never as a long paragraph.
    sentences = [
        sentence.strip()
        for sentence in re.split(
            r"(?<=[.!?])\s+", dedupe_description(chosen[0]["description"])
        )
        if sentence.strip()
    ]
    return "\n".join(sentences[:_LEGACY_DESCRIPTION_LINES])


def _visible_certifications(
    names: list, raw_data: dict, dependencies: ProfileProjectionDependencies
) -> list:
    """Drop certifications the candidate removed from their profile."""
    from app.profile.service import certification_key

    removed = {
        certification_key(name)
        for name in [
            *(raw_data.get("certifications_removed") or []),
            *dependencies.normalize_certifications(
                raw_data.get("certifications_removed") or []
            ),
        ]
    }
    removed.discard("")
    return [name for name in names if certification_key(name) not in removed]


def normalize_for_frontend(
    candidate: dict, dependencies: ProfileProjectionDependencies
) -> dict:
    work_exp = dependencies.sort_experience(candidate.get("work_experience") or [])
    experience = []
    for i, work in enumerate(work_exp):
        start = dependencies.truncate_date_to_month(
            work.get("start_date") or work.get("startDate") or ""
        )
        raw_end = work.get("end_date") or work.get("endDate") or ""
        end = dependencies.truncate_date_to_month(raw_end) if raw_end else ""
        current = not raw_end or dependencies.is_open_ended_experience_value(raw_end)
        dates = " — ".join(filter(None, [start, "Present" if current else end]))
        experience.append(
            {
                "id": work.get("id", f"exp-{i}"),
                "title": work.get("title", ""),
                "company": work.get("company", ""),
                "start_date": start,
                "end_date": end,
                "dates": dates,
                "description": work.get("description", ""),
            }
        )
    for i, work in enumerate(work_exp):
        if i >= len(experience):
            break
        experience[i]["start_date"] = dependencies.truncate_date_to_month(
            work.get("start_date") or work.get("startDate") or ""
        )
        experience[i]["end_date"] = dependencies.truncate_date_to_month(
            work.get("end_date") or work.get("endDate") or ""
        )
        if not experience[i].get("dates"):
            raw_end = work.get("end_date") or work.get("endDate") or ""
            experience[i]["dates"] = " — ".join(
                filter(
                    None,
                    [
                        experience[i]["start_date"],
                        experience[i]["end_date"]
                        or (
                            "Present"
                            if dependencies.is_open_ended_experience_value(raw_end)
                            else ""
                        ),
                    ],
                )
            )

    education = []
    for i, item in enumerate(candidate.get("education") or []):
        start = dependencies.truncate_date_to_month(item.get("start_date") or "")
        end = dependencies.truncate_date_to_month(item.get("end_date") or "")
        dates = " — ".join(filter(None, [start, end]))
        if not dates:
            dates = dependencies.normalize_experience_text(
                item.get("dates") or item.get("duration") or ""
            )
        education.append(
            {
                "id": item.get("id", f"edu-{i}"),
                "degree": item.get("degree", ""),
                "institution": item.get("institution", ""),
                "dates": dates,
            }
        )

    raw_data = candidate.get("raw_data") or {}
    if isinstance(raw_data, str):
        try:
            raw_data = json.loads(raw_data)
        except Exception:
            raw_data = {}
    voice_resume = raw_data.get("voice_intake")
    if not isinstance(voice_resume, dict):
        voice_resume = dependencies.build_voice_intake_resume(
            {**candidate, "raw_data": raw_data}
        )
    strength = dependencies.calculate_profile_strength(
        candidate, raw_data, candidate.get("_prefs_row")
    )
    strength = dependencies.apply_strength_override(candidate, strength)
    preferences = candidate.get("_prefs_row") or {}

    def preference_value(field: str, fallback: Any = None) -> Any:
        """Read canonical preferences and repair legacy partial rows."""
        value = preferences.get(field)
        if value is None:
            return fallback
        # A pre-existing preferences row may still contain an empty JSON
        # default while chat/voice has the durable value in raw_data.
        # Explicit boolean False remains authoritative.
        if isinstance(value, list) and not value and fallback:
            return fallback
        return value

    certifications = _visible_certifications(
        dependencies.normalize_certifications(raw_data.get("certifications") or []),
        raw_data,
        dependencies,
    )
    key_skills = dependencies.normalize_skills(
        candidate.get("skills") or [], certifications=certifications
    )
    preference_view = dependencies.classify_preferences(
        preference_value("preferred_roles", raw_data.get("preferred_roles")) or [],
        preference_value("employment_types", raw_data.get("employment_types")) or [],
        {"willing_to_relocate": preference_value("willing_to_relocate", raw_data.get("willing_to_relocate"))},
    )
    preferred_locations = preference_value(
        "preferred_locations",
        raw_data.get("preferred_locations") or raw_data.get("location_preferences"),
    ) or []
    if isinstance(preferred_locations, str):
        preferred_locations = [preferred_locations]
    preferred_locations = [
        item for item in preferred_locations
        if isinstance(item, str)
        and not re.search(r"\bflexible\b.*\blocation|\banywhere\b|\bany location\b", item, re.I)
    ]
    remote_preference = preference_value(
        "remote_preference", raw_data.get("remote_preference") or raw_data.get("work_type_preference")
    )
    if isinstance(remote_preference, str):
        remote_preference = {
            "remote only": "Remote",
            "remote": "Remote",
            "hybrid": "Hybrid",
            "on site": "On-site",
            "on-site": "On-site",
            "onsite": "On-site",
            "flexible": "Flexible",
        }.get(" ".join(remote_preference.casefold().split()), remote_preference)
    salary_expectation = raw_data.get("salary_expectation") or raw_data.get("expected_salary", "")
    if isinstance(salary_expectation, str):
        # "around 5 lakhs per annum" shows as "₹5 LPA".
        salary_expectation = normalize_salary(salary_expectation)
    location = candidate.get("location", "")
    if not dependencies.is_actual_location(location):
        location = raw_data.get("location", "")
    # Older voice extractions stored job-search status as availability.
    stated_availability = next(
        (
            value
            for value in (raw_data.get("availability"), raw_data.get("notice_period"))
            if is_start_timing(value)
        ),
        "",
    )
    profile = {
        "candidate_id": str(candidate.get("id") or candidate.get("candidate_id") or ""),
        "name": candidate.get("display_name") or candidate.get("name", ""),
        "auth_name": candidate.get("auth_name"),
        "resume_name": candidate.get("resume_name"),
        "display_name": candidate.get("display_name") or candidate.get("name", ""),
        "display_name_source": candidate.get("display_name_source"),
        "email": candidate.get("email", ""),
        "phone": candidate.get("phone", ""),
        "opportunity_type": dependencies.public_opportunity_type(candidate.get("opportunity_type")) or "job",
        "location": location,
        "headline": candidate.get("headline", "") or candidate.get("current_role", ""),
        "current_company": candidate.get("current_company", ""),
        "bio": candidate.get("summary", ""),
        "experience_years": (
            candidate.get("experience_years")
            if candidate.get("experience_years") is not None
            else candidate.get("total_experience_years")
        ),
        "keySkills": key_skills,
        "experience": experience,
        "education": education,
        "availability": dependencies.normalize_availability(stated_availability)
        or stated_availability,
        "notice_period": next(
            (
                value
                for value in (raw_data.get("notice_period"), raw_data.get("availability"))
                if is_start_timing(value)
            ),
            "",
        ),
        "salary_expectation": salary_expectation,
        "preferred_roles": preference_view.get("preferred_roles", []),
        "preferred_locations": preferred_locations,
        "open_to_any_location": bool(raw_data.get("open_to_any_location")),
        "employment_types": preference_view.get("employment_types", []),
        "remote_preference": remote_preference,
        "job_search_status": preference_value("job_search_status"),
        "willing_to_relocate": preference_view.get("willing_to_relocate"),
        "certifications": certifications,
        "projects": dependencies.normalize_projects(raw_data.get("projects")),
        "additional_information": raw_data.get("additional_information", ""),
        "hobbies": raw_data.get("hobbies") or raw_data.get("interests") or [],
        "parsing_status": candidate.get("parsing_status", ""),
        "last_error": candidate.get("last_error", ""),
        "photo_url": dependencies.candidate_photo_url(candidate, raw_data),
        "profile_strength_percent": strength["percent"],
        "profile_strength_label": strength["label"],
        "strengthPercent": strength["percent"],
        "strength": strength["label"],
        "profile_strength_detail": strength,
        "recommendation_readiness": strength.get("recommendation_readiness"),
    }
    if isinstance(raw_data.get("profile_writer"), dict):
        writer_profile = raw_data["profile_writer"]
        writer_display = writer_profile.get("display") or {}
        writer_filters = writer_profile.get("filters") or {}
        profile["profile_writer"] = writer_profile
        profile["profile_writer_display"] = writer_display
        profile["profile_writer_filters"] = writer_profile.get("filters") or {}
        profile["profile_writer_to_confirm"] = writer_profile.get("to_confirm") or []
        # The writer is authoritative for candidate-facing content once a
        # valid result exists. Keep legacy keys in the response for clients
        # that have not migrated yet, but source their values from the writer.
        if writer_display.get("headline"):
            profile["headline"] = writer_display["headline"]
        if writer_display.get("summary"):
            profile["bio"] = writer_display["summary"]
        writer_skills = writer_display.get("skills") or []
        if writer_skills:
            profile["keySkills"] = [
                item.get("name")
                for item in writer_skills
                if isinstance(item, dict) and item.get("name")
            ]
        writer_experience = writer_display.get("experience") or []
        if writer_experience:
            profile["experience"] = [
                {
                    **item,
                    "start_date": item.get("start"),
                    "end_date": item.get("end"),
                    "description": _writer_role_description(item)
                    or _legacy_role_description(item, experience),
                }
                for item in writer_experience
                if isinstance(item, dict)
            ]
        # Union, not replacement: a certification saved by a manual edit, the
        # resume or an earlier run stays visible even if one writer run
        # leaves it out. Certifications the candidate deleted stay hidden.
        profile["certifications"] = _visible_certifications(
            dependencies.normalize_certifications(
                [
                    *(
                        item.get("name")
                        for item in writer_display.get("certifications") or []
                        if isinstance(item, dict) and item.get("name")
                    ),
                    *(raw_data.get("certifications") or []),
                ]
            ),
            raw_data,
            dependencies,
        )
        writer_education = writer_display.get("education") or []
        if writer_education:
            profile["education"] = [
                {
                    "degree": item.get("credential", ""),
                    "institution": item.get("institution"),
                    "end_date": item.get("year"),
                }
                for item in writer_education
                if isinstance(item, dict)
            ]
        if writer_filters.get("target_titles"):
            profile["preferred_roles"] = writer_filters["target_titles"]
    # The profile shows a short version of each role; the "full resume
    # details" view lists every resume line of that role and every skill.
    resumes = resume_roles({**candidate, "raw_data": raw_data})
    for role in profile["experience"]:
        if isinstance(role, dict):
            role["resume_points"] = resume_points_for(role, resumes)
    profile["resume_skills"] = key_skills
    if isinstance(raw_data.get("voice_intake_summary"), dict):
        profile["voice_intake_summary_source"] = raw_data["voice_intake_summary"]
    if voice_resume:
        profile["voice_intake_resume"] = voice_resume
    profile.update(
        dependencies.build_career_gap_vapi_vars(
            {**candidate, "experience": experience, "raw_data": raw_data}
        )
    )
    return profile

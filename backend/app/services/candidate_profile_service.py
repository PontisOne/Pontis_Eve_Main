from __future__ import annotations

import base64
import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import text

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CandidateProfileDependencies:
    parse_raw_data: Callable[[Any], dict]
    validate_photo_upload: Callable[[str, bytes], str]
    candidate_photo_dir: Callable[[str], Path]
    photo_view_url: Callable[[str, str], str]
    resolve_photo_path: Callable[[str, Any], Path | None]
    restore_photo: Callable[[str, dict], Path | None]
    delete_photo: Callable[[str, Any], Any]
    session_local: Callable[..., Any]
    profile_cache: Callable[..., Any]
    http_exception: Callable[..., Exception]


@dataclass(frozen=True)
class CandidateProfileReadDependencies:
    get_profile_payload: Callable[[str], Any]
    get_candidate_row: Callable[[str], Any]
    load_certificates: Callable[[str], Any]
    parse_raw_data: Callable[[Any], dict]
    session_local: Callable[..., Any]
    apply_strength_override: Callable[[dict, dict], dict]
    normalize_frontend: Callable[[dict], dict] | None = None
    missing_questions: Callable[[dict, dict | None], Any] | None = None


@dataclass(frozen=True)
class ProfileProjectionDependencies:
    sort_experience: Callable[[list], list]
    truncate_month: Callable[[Any], str]
    is_open_ended: Callable[[Any], bool]
    normalize_experience_text: Callable[[Any], str]
    build_voice_resume: Callable[[dict], dict | None]
    profile_strength: Callable[[dict, dict, Any], dict]
    apply_strength_override: Callable[[dict, dict], dict]
    normalize_certifications: Callable[[Any], list]
    normalize_skills: Callable[..., list]
    normalize_projects: Callable[[Any], list]
    normalize_availability: Callable[[Any], Any]
    classify_preferences: Callable[..., dict]
    public_opportunity_type: Callable[[Any], Any]
    photo_url: Callable[[dict, dict], Any]
    career_gap_vars: Callable[[dict], dict]
    is_actual_job_role: Callable[[Any], bool] | None = None
    is_actual_location: Callable[[Any], bool] | None = None


@dataclass(frozen=True)
class CandidateRowDependencies:
    session_local: Callable[[], Any]
    text: Callable[[str], Any]
    profile_cache: Any
    http_exception: Callable[..., Exception]


@dataclass(frozen=True)
class CandidateSkillDependencies:
    parse_raw_data: Callable[[Any], dict]
    normalize_skills: Callable[..., list]


def candidate_profile_skills(candidate: dict, dependencies: CandidateSkillDependencies) -> list[str]:
    """Collect explicit persisted skill evidence without mining free-form prose."""
    parsed = dependencies.parse_raw_data(candidate.get("parsed_resume_json"))
    raw = dependencies.parse_raw_data(candidate.get("raw_data"))
    skill_keys = {
        "skills", "skill", "technical_skills", "key_skills", "competencies",
        "technologies", "technology", "tools", "frameworks", "languages",
    }
    evidence: list[Any] = [candidate.get("skills") or []]

    def collect(value: Any) -> None:
        if not isinstance(value, dict):
            return
        for child_key, child in value.items():
            normalized_key = str(child_key).replace("-", "_").casefold()
            if normalized_key in skill_keys:
                evidence.append(child)
            if isinstance(child, (dict, list, tuple, set)):
                collect(child)

    collect(parsed)
    collect(raw)
    return dependencies.normalize_skills(evidence)


@dataclass(frozen=True)
class CandidateProfileUpdateDependencies:
    get_candidate_row: Callable[[str], Any]
    parse_raw_data: Callable[[Any], dict]
    session_local: Callable[..., Any]
    profile_cache: Callable[..., Any]
    get_profile_payload: Callable[[str], Any]
    trigger_matching: Callable[[str], Any]


async def update_profile(candidate_id: str, body: Any, dependencies: CandidateProfileUpdateDependencies) -> dict:
    existing = await dependencies.get_candidate_row(candidate_id)
    raw = dependencies.parse_raw_data(existing.get("raw_data"))
    parsed = dependencies.parse_raw_data(existing.get("parsed_resume_json"))

    def clean_text(value: Any, limit: int = 5000) -> str:
        return str(value or "").strip()[:limit]

    def clean_list(values: list[Any], limit: int = 100) -> list[str]:
        result: list[str] = []
        for value in values[:limit]:
            item = clean_text(value, 300)
            if item and item.casefold() not in {entry.casefold() for entry in result}:
                result.append(item)
        return result

    work_experience = []
    for record in body.work_experience[:50]:
        item = {
            key: clean_text(record.get(key), 5000 if key in ("description", "summary") else 300)
            for key in ("title", "company", "dates", "description", "summary", "duration", "start_date", "startDate", "end_date", "endDate", "location", "role")
            if record.get(key) not in (None, "")
        }
        for key in ("title", "company", "dates", "description"):
            item.setdefault(key, "")
        if item["title"] or item["company"]:
            work_experience.append(item)

    education = []
    for record in body.education[:30]:
        item = {
            key: clean_text(record.get(key), 300)
            for key in ("degree", "institution", "dates", "duration", "start_date", "startDate", "end_date", "endDate", "field", "grade", "gpa", "cgpa", "percentage")
            if record.get(key) not in (None, "")
        }
        for key in ("degree", "institution", "dates"):
            item.setdefault(key, "")
        if item["degree"] or item["institution"]:
            education.append(item)

    fields_set = getattr(body, "model_fields_set", set())
    existing_raw = raw.copy()
    skills = clean_list(body.skills) if "skills" in fields_set else existing.get("skills") or parsed.get("skills") or []
    certifications = clean_list(body.certifications) if "certifications" in fields_set else existing_raw.get("certifications") or []
    preferred_roles = clean_list(body.preferred_roles) if "preferred_roles" in fields_set else existing_raw.get("preferred_roles") or []
    hobbies = clean_list(body.hobbies) if "hobbies" in fields_set else existing_raw.get("hobbies") or existing_raw.get("interests") or []
    availability = clean_text(body.availability, 200) if "availability" in fields_set else clean_text(existing_raw.get("availability"), 200)
    raw.update({
        "availability": availability,
        "notice_period": availability,
        "expected_salary": clean_text(body.salary_expectation, 200),
        "certifications": certifications,
        "preferred_roles": preferred_roles,
        "additional_information": clean_text(body.additional_information),
        "hobbies": hobbies,
        "interests": hobbies,
    })
    if "work_experience" not in fields_set:
        work_experience = parsed.get("work_experience") or existing.get("work_experience") or []
    if "education" not in fields_set:
        education = parsed.get("education") or existing.get("education") or []
    parsed.update({"work_experience": work_experience, "education": education, "skills": skills, "certifications": certifications})
    years_value = body.experience_years if body.experience_years is not None else existing.get("experience_years")
    years = max(0.0, min(float(years_value or 0), 80.0))
    matching_changed = any(
        (
            key in fields_set
            and value != existing_value
        )
        for key, value, existing_value in (
            ("headline", body.headline, existing.get("current_role") or ""),
            ("location", body.location, existing.get("location") or ""),
            ("experience_years", years, existing.get("experience_years")),
            ("work_experience", work_experience, existing.get("work_experience") or []),
            ("education", education, existing.get("education") or []),
            ("skills", skills, existing.get("skills") or []),
            ("certifications", certifications, existing_raw.get("certifications") or []),
            ("preferred_roles", preferred_roles, existing_raw.get("preferred_roles") or []),
            ("availability", availability, existing_raw.get("availability") or ""),
        )
    )
    async with dependencies.session_local() as db:
        await db.execute(
            text('UPDATE candidates SET name = :name, "current_role" = :headline, location = :location, experience_years = :experience_years, summary = :bio, work_experience = CAST(:work_experience AS json), education = CAST(:education AS json), skills = CAST(:skills AS json), raw_data = CAST(:raw_data AS jsonb), parsed_resume_json = CAST(:parsed_resume AS jsonb), updated_at = now() WHERE id = :cid'),
            {
                "cid": candidate_id,
                "name": clean_text(body.name, 300),
                "headline": clean_text(body.headline, 300),
                "location": clean_text(body.location, 300),
                "experience_years": years,
                "bio": clean_text(body.bio),
                "work_experience": json.dumps(work_experience),
                "education": json.dumps(education),
                "skills": json.dumps(skills),
                "raw_data": json.dumps(raw),
                "parsed_resume": json.dumps(parsed),
            },
        )
        await db.commit()
    await dependencies.profile_cache().invalidate(candidate_id)
    if matching_changed:
        asyncio.ensure_future(dependencies.trigger_matching(candidate_id))
    return await dependencies.get_profile_payload(candidate_id)


async def get_profile(candidate_id: str, dependencies: CandidateProfileReadDependencies) -> dict:
    return await dependencies.get_profile_payload(candidate_id)


async def load_candidate_certificates(candidate_id: str, dependencies: CandidateProfileReadDependencies) -> list[dict]:
    async with dependencies.session_local() as db:
        rows = await db.execute(
            text("SELECT id, file_name, file_path FROM candidate_certificates WHERE candidate_id = :cid ORDER BY created_at ASC"),
            {"cid": candidate_id},
        )
        result = rows.fetchall() if hasattr(rows, "fetchall") else list(getattr(rows, "all", lambda: [])())
    return [{"id": str(row[0]), "file_name": row[1], "file_path": row[2]} for row in result]


async def get_profile_payload(candidate_id: str, dependencies: CandidateProfileReadDependencies) -> dict:
    row = await dependencies.get_candidate_row(candidate_id)
    enriched = dict(row)
    enriched["candidate_certificates"] = await load_candidate_certificates(candidate_id, dependencies)
    async with dependencies.session_local() as db:
        result = await db.execute(text("SELECT * FROM candidate_preferences WHERE candidate_id = :cid LIMIT 1"), {"cid": candidate_id})
        prefs = result.mappings().fetchone()
    enriched["_prefs_row"] = dict(prefs) if prefs else None
    payload = dependencies.normalize_frontend(enriched) if dependencies.normalize_frontend else enriched
    if dependencies.missing_questions:
        payload["missing_questions"] = await dependencies.missing_questions(enriched, enriched["_prefs_row"])
    return payload


async def get_candidate_row(candidate_id: str, dependencies: CandidateRowDependencies) -> dict:
    cached = await dependencies.profile_cache.get(candidate_id)
    if cached:
        return cached
    async with dependencies.session_local() as db:
        result = await db.execute(dependencies.text("SELECT * FROM candidates WHERE id = :cid LIMIT 1"), {"cid": candidate_id})
        row = result.mappings().fetchone()
    if not row:
        raise dependencies.http_exception(status_code=404, detail="Candidate not found.")
    candidate = dict(row)
    try:
        async with dependencies.session_local() as db:
            active = await db.execute(dependencies.text("SELECT expires_at FROM candidate_subscriptions WHERE candidate_id = :cid AND status = 'active' AND expires_at > now() ORDER BY expires_at DESC LIMIT 1"), {"cid": candidate_id})
            expires_at = active.scalar()
        candidate["subscription_active"] = bool(expires_at)
        candidate["subscription_status"] = "active" if expires_at else "free"
    except Exception:
        candidate["subscription_active"] = False
    await dependencies.profile_cache.set(candidate_id, candidate)
    return candidate


async def get_candidate_row_for_update(db: Any, candidate_id: str, dependencies: CandidateRowDependencies) -> dict:
    statement = "SELECT * FROM candidates WHERE id = :cid LIMIT 1"
    bind = getattr(db, "bind", None)
    if getattr(getattr(bind, "dialect", None), "name", "") == "postgresql":
        statement += " FOR UPDATE"
    result = await db.execute(dependencies.text(statement), {"cid": candidate_id})
    row = result.mappings().fetchone()
    if not row:
        raise dependencies.http_exception(status_code=404, detail="Candidate not found.")
    return dict(row)


def normalize_for_frontend(candidate: dict, dependencies: ProfileProjectionDependencies) -> dict:
    raw_work = dependencies.sort_experience(candidate.get("work_experience") or [])
    experience = []
    for index, item in enumerate(raw_work):
        start = dependencies.truncate_month(item.get("start_date") or item.get("startDate") or "")
        raw_end = item.get("end_date") or item.get("endDate") or ""
        end = dependencies.truncate_month(raw_end) if raw_end else ""
        dates = " — ".join(filter(None, [start, "Present" if (not raw_end or dependencies.is_open_ended(raw_end)) else end]))
        experience.append({"id": item.get("id", f"exp-{index}"), "title": item.get("title", ""), "company": item.get("company", ""), "start_date": start, "end_date": end, "dates": dates, "description": item.get("description", "")})
    education = []
    for index, item in enumerate(candidate.get("education") or []):
        start = dependencies.truncate_month(item.get("start_date") or "")
        end = dependencies.truncate_month(item.get("end_date") or "")
        dates = " — ".join(filter(None, [start, end])) or dependencies.normalize_experience_text(item.get("dates") or item.get("duration") or "")
        education.append({"id": item.get("id", f"edu-{index}"), "degree": item.get("degree", ""), "institution": item.get("institution", ""), "dates": dates})
    raw = candidate.get("raw_data") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    voice_resume = raw.get("voice_intake")
    if not isinstance(voice_resume, dict):
        voice_resume = dependencies.build_voice_resume({**candidate, "raw_data": raw})
    strength = dependencies.profile_strength(candidate, raw, candidate.get("_prefs_row"))
    strength = dependencies.apply_strength_override(candidate, strength)
    prefs = candidate.get("_prefs_row") or {}
    def pref(name, fallback=None):
        return fallback if prefs.get(name) is None else prefs.get(name)
    certs = dependencies.normalize_certifications(raw.get("certifications") or [])
    skills = dependencies.normalize_skills(candidate.get("skills") or [], certifications=certs)
    preference_view = dependencies.classify_preferences(pref("preferred_roles", raw.get("preferred_roles")) or [], pref("employment_types", raw.get("employment_types")) or [], {"willing_to_relocate": pref("willing_to_relocate", raw.get("willing_to_relocate"))})
    current_role = candidate.get("current_role", "")
    if dependencies.is_actual_job_role and not dependencies.is_actual_job_role(current_role):
        current_role = ""
    location = candidate.get("location", "")
    if dependencies.is_actual_location and not dependencies.is_actual_location(location):
        location = raw.get("location", "")
    profile = {"candidate_id": str(candidate.get("id") or candidate.get("candidate_id") or ""), "name": candidate.get("name", ""), "email": candidate.get("email", ""), "phone": candidate.get("phone", ""), "opportunity_type": dependencies.public_opportunity_type(candidate.get("opportunity_type")) or "job", "location": location, "headline": current_role or candidate.get("headline", ""), "current_company": candidate.get("current_company", ""), "bio": candidate.get("summary", ""), "experience_years": candidate.get("experience_years") or candidate.get("total_experience_years"), "keySkills": skills, "experience": experience, "education": education, "availability": dependencies.normalize_availability(raw.get("availability", "")) or raw.get("availability", ""), "salary_expectation": raw.get("salary_expectation", ""), "preferred_roles": preference_view.get("preferred_roles", []), "employment_types": preference_view.get("employment_types", []), "willing_to_relocate": preference_view.get("willing_to_relocate"), "certifications": certs, "projects": dependencies.normalize_projects(raw.get("projects")), "additional_information": raw.get("additional_information", ""), "hobbies": raw.get("hobbies") or raw.get("interests") or [], "parsing_status": candidate.get("parsing_status", ""), "photo_url": dependencies.photo_url(candidate, raw), "profile_strength_percent": strength["percent"], "profile_strength_label": strength["label"], "strengthPercent": strength["percent"], "strength": strength["label"], "profile_strength_detail": strength, "recommendation_readiness": strength.get("recommendation_readiness")}
    if isinstance(raw.get("voice_intake_summary"), dict):
        profile["voice_intake_summary_source"] = raw["voice_intake_summary"]
    if voice_resume:
        profile["voice_intake_resume"] = voice_resume
    profile.update(dependencies.career_gap_vars({**candidate, "experience": experience, "raw_data": raw}))
    return profile


async def get_profile_strength(
    candidate_id: str, dependencies: CandidateProfileReadDependencies
) -> dict:
    from profile_strength_service import calculate_profile_strength_v2

    candidate = await dependencies.get_candidate_row(candidate_id)
    candidate["candidate_certificates"] = await dependencies.load_certificates(candidate_id)
    raw_data = dependencies.parse_raw_data(candidate.get("raw_data"))
    async with dependencies.session_local() as db:
        row = await db.execute(
            text("SELECT * FROM candidate_preferences WHERE candidate_id = :cid LIMIT 1"),
            {"cid": candidate_id},
        )
        prefs_row_result = row.mappings().fetchone()
    prefs_row = dict(prefs_row_result) if prefs_row_result else None
    result = calculate_profile_strength_v2(candidate, raw_data, prefs_row)
    return dependencies.apply_strength_override(candidate, result)


async def upload_photo(candidate_id: str, existing: dict, file_bytes: bytes, content_type: str, dependencies: CandidateProfileDependencies) -> dict:
    canonical_id = str(existing.get("id") or existing.get("candidate_id") or candidate_id)
    ext = dependencies.validate_photo_upload(content_type, file_bytes)
    version = uuid.uuid4().hex
    dest_dir = dependencies.candidate_photo_dir(canonical_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / f"{version}{ext}"
    raw = dependencies.parse_raw_data(existing.get("raw_data"))
    previous = dependencies.resolve_photo_path(canonical_id, raw.get("photo_file_path"))
    try:
        dest_path.write_bytes(file_bytes)
        raw["photo_url"] = dependencies.photo_view_url(canonical_id, version)
        raw["photo_file_path"] = str(dest_path)
        raw["photo_version"] = version
        raw["photo_content_base64"] = base64.b64encode(file_bytes).decode("ascii")
        async with dependencies.session_local() as db:
            await db.execute(text("UPDATE candidates SET raw_data = CAST(:rd AS jsonb), updated_at = now() WHERE id = :cid"), {"rd": json.dumps(raw), "cid": canonical_id})
            await db.commit()
        await dependencies.profile_cache().invalidate(canonical_id)
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise
    if previous and previous != dest_path:
        await dependencies.delete_photo(canonical_id, str(previous))
    return {"photo_url": raw["photo_url"]}


async def view_photo(candidate_id: str, existing: dict, dependencies: CandidateProfileDependencies) -> Path:
    canonical_id = str(existing.get("id") or existing.get("candidate_id") or candidate_id)
    raw = dependencies.parse_raw_data(existing.get("raw_data"))
    path = dependencies.resolve_photo_path(canonical_id, raw.get("photo_file_path"))
    if path and not path.exists():
        path = dependencies.restore_photo(canonical_id, raw)
    if not path or not path.exists():
        raise dependencies.http_exception(status_code=404, detail="No profile photo.")
    return path


async def delete_photo(candidate_id: str, existing: dict, dependencies: CandidateProfileDependencies) -> dict:
    raw = dependencies.parse_raw_data(existing.get("raw_data"))
    path = raw.get("photo_file_path")
    for key in ("photo_url", "photo_file_path", "photo_version", "photo_content_base64"):
        raw.pop(key, None)
    async with dependencies.session_local() as db:
        await db.execute(text("UPDATE candidates SET raw_data = CAST(:rd AS jsonb), updated_at = now() WHERE id = :cid"), {"rd": json.dumps(raw), "cid": candidate_id})
        await db.commit()
    await dependencies.profile_cache().invalidate(candidate_id)
    await dependencies.delete_photo(candidate_id, path)
    return {"photo_url": None, "status": "deleted"}

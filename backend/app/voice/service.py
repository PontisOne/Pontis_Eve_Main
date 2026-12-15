"""Voice intake and interview domain services.

Dependencies are supplied by the application composition layer; this module
never imports the FastAPI composition module.
"""

from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
import hashlib
import hmac
import itertools
import json
import logging
import math
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FunctionType
from typing import Any, Callable, Literal

from fastapi import Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from starlette.requests import Request as StarletteRequest

from app.profile.availability import is_start_timing
from app.profile.experience_text import dedupe_description

logger = logging.getLogger(__name__)


def _voice_transcript_hash(transcript: str | None) -> str:
    normalized = re.sub(r"\s+", " ", str(transcript or "").casefold()).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _cached_voice_analysis(existing_vi: dict[str, Any], transcript: str) -> dict[str, Any] | None:
    cache = existing_vi.get("analysis_cache")
    if not isinstance(cache, dict):
        return None
    if cache.get("transcript_hash") != _voice_transcript_hash(transcript):
        return None
    result = cache.get("result")
    return result if isinstance(result, dict) else None


def _is_explicit_correction_message(message: str) -> bool:
    return bool(
        re.search(
            r"\b(?:actually|but|not)\b|\bno longer\b|\bcorrect(?:ion|ed)?\b|"
            r"\bi said\b|\bI meant\b",
            message or "",
            re.IGNORECASE,
        )
    )


@dataclass(frozen=True)
class VoiceDependencies:
    """Explicit composition contract for the Voice intake service."""

    logger: logging.Logger
    session_local: Callable[..., Any]
    profile_cache: Any
    openai_client: Any
    sarvam_model: str
    authorize_candidate: Callable[..., Any]
    get_bearer_token: Callable[..., Any]
    get_candidate_row: Callable[..., Any]
    issue_candidate_session_token: Callable[..., Any]
    load_candidate_certificates: Callable[..., Any]
    parse_raw_data: Callable[..., dict]
    normalize_for_frontend: Callable[..., dict]
    merge_voice_into_profile: Callable[..., dict]
    upsert_candidate_preferences: Callable[..., Any]
    increment_matching_profile_revision: Callable[..., Any]
    trigger_matching: Callable[..., Any]
    save_voice_intake_resume: Callable[..., Any]
    schedule_voice_intake_matching: Callable[..., Any]
    schedule_matching_refresh_in_transaction: Callable[..., Any]
    sync_voice_ledger: Callable[..., Any]
    sync_profile_updates_to_ledger: Callable[..., Any]
    extract_narrative_facts: Callable[..., Any]
    persist_narrative_facts: Callable[..., Any]
    build_voice_intake_resume_from_notes: Callable[..., Any]
    llm_analyze_intake: Callable[..., Any]
    extract_voice_info: Callable[..., Any]
    persist_voice_intake_profile_state: Callable[..., Any]
    voice_intake_timing: Callable[..., Any]
    normalize_voice_notes: Callable[..., Any]
    voice_intake_gate: Callable[..., Any]
    voice_intake_turn_pairs: Callable[..., Any]
    voice_intake_turns_to_transcript: Callable[..., Any]
    append_demonstrated_skill_evidence: Callable[..., Any]
    clean_str: Callable[..., str]
    sanitize_profile_field_mapping: Callable[..., dict]
    normalize_candidate_opportunity_type: Callable[..., Any]
    normalize_certifications: Callable[..., Any]
    normalize_employment_types: Callable[..., Any]
    normalize_experience_text: Callable[..., str]
    normalize_preference_list: Callable[..., Any]
    normalize_preferred_roles: Callable[..., Any]
    is_open_ended_experience_value: Callable[..., bool]
    parse_experience_date: Callable[..., Any]
    detect_employment_gap: Callable[..., Any]
    detect_correction_updates: Callable[..., dict]
    run_profile_ai: Callable[[str], Any] | None = None


_dependencies: VoiceDependencies | None = None


def _deps() -> VoiceDependencies:
    if _dependencies is None:
        raise RuntimeError("Voice dependencies are not configured")
    return _dependencies


def configure_dependencies(dependencies: VoiceDependencies) -> None:
    """Bind the explicit Voice composition contract."""
    global _dependencies
    _dependencies = dependencies

    # Keep the existing internal call sites and monkeypatch-compatible names,
    # but populate them only from the typed contract rather than a namespace.
    global logger, SessionLocal, profile_cache, openai_client, SARVAM_MODEL
    global _authorize_candidate, _get_bearer_token, _get_candidate_row
    global _issue_candidate_session_token, _load_candidate_certificates
    global _parse_raw_data, _normalize_for_frontend, _merge_voice_into_profile
    global _upsert_candidate_preferences, _increment_matching_profile_revision
    global _trigger_matching, _save_voice_intake_resume, _schedule_voice_intake_matching
    global _schedule_matching_refresh_in_transaction
    global _sync_voice_ledger, _sync_profile_updates_to_ledger
    global _extract_narrative_facts, _persist_narrative_facts
    global _build_voice_intake_resume_from_notes, _llm_analyze_intake
    global _extract_voice_info, _persist_voice_intake_profile_state
    global _voice_intake_timing
    global _normalize_voice_notes, _voice_intake_gate, _voice_intake_turn_pairs
    global _voice_intake_turns_to_transcript, _append_demonstrated_skill_evidence
    global _clean_str, _sanitize_profile_field_mapping
    global _normalize_candidate_opportunity_type, _normalize_certifications
    global _normalize_employment_types, _normalize_experience_text
    global _normalize_preference_list, _normalize_preferred_roles
    global _is_open_ended_experience_value, _parse_experience_date
    global _detect_employment_gap
    global _detect_correction_updates

    logger = dependencies.logger
    SessionLocal = dependencies.session_local
    profile_cache = dependencies.profile_cache
    openai_client = dependencies.openai_client
    SARVAM_MODEL = dependencies.sarvam_model
    _authorize_candidate = dependencies.authorize_candidate
    _get_bearer_token = dependencies.get_bearer_token
    _get_candidate_row = dependencies.get_candidate_row
    _issue_candidate_session_token = dependencies.issue_candidate_session_token
    _load_candidate_certificates = dependencies.load_candidate_certificates
    _parse_raw_data = dependencies.parse_raw_data
    _normalize_for_frontend = dependencies.normalize_for_frontend
    _merge_voice_into_profile = dependencies.merge_voice_into_profile
    _upsert_candidate_preferences = dependencies.upsert_candidate_preferences
    _increment_matching_profile_revision = dependencies.increment_matching_profile_revision
    _trigger_matching = dependencies.trigger_matching
    _save_voice_intake_resume = dependencies.save_voice_intake_resume
    _schedule_voice_intake_matching = dependencies.schedule_voice_intake_matching
    _schedule_matching_refresh_in_transaction = (
        dependencies.schedule_matching_refresh_in_transaction
    )
    _sync_voice_ledger = dependencies.sync_voice_ledger
    _sync_profile_updates_to_ledger = dependencies.sync_profile_updates_to_ledger
    _extract_narrative_facts = dependencies.extract_narrative_facts
    _persist_narrative_facts = dependencies.persist_narrative_facts
    _build_voice_intake_resume_from_notes = dependencies.build_voice_intake_resume_from_notes
    _llm_analyze_intake = dependencies.llm_analyze_intake
    _extract_voice_info = dependencies.extract_voice_info
    _persist_voice_intake_profile_state = dependencies.persist_voice_intake_profile_state
    _voice_intake_timing = dependencies.voice_intake_timing
    _normalize_voice_notes = dependencies.normalize_voice_notes
    _voice_intake_gate = dependencies.voice_intake_gate
    _voice_intake_turn_pairs = dependencies.voice_intake_turn_pairs
    _voice_intake_turns_to_transcript = dependencies.voice_intake_turns_to_transcript
    _append_demonstrated_skill_evidence = dependencies.append_demonstrated_skill_evidence
    _clean_str = dependencies.clean_str
    _sanitize_profile_field_mapping = dependencies.sanitize_profile_field_mapping
    _normalize_candidate_opportunity_type = dependencies.normalize_candidate_opportunity_type
    _normalize_certifications = dependencies.normalize_certifications
    _normalize_employment_types = dependencies.normalize_employment_types
    _normalize_experience_text = dependencies.normalize_experience_text
    _normalize_preference_list = dependencies.normalize_preference_list
    _normalize_preferred_roles = dependencies.normalize_preferred_roles
    _is_open_ended_experience_value = dependencies.is_open_ended_experience_value
    _parse_experience_date = dependencies.parse_experience_date
    _detect_employment_gap = dependencies.detect_employment_gap
    _detect_correction_updates = dependencies.detect_correction_updates


async def _persist_voice_narrative_facts(
    candidate_id: str,
    analysis: dict[str, Any],
    completed_turns: list[dict[str, Any]],
    session_id: str | None = None,
    source_message_id: str | None = None,
) -> list[dict[str, Any]]:
    """Reuse chat's typed fact validation and persistence for Adam evidence."""
    candidate_text = "\n".join(
        str(turn.get("answer") or "")
        for turn in completed_turns
        if isinstance(turn, dict) and turn.get("answer")
    )
    facts = _extract_narrative_facts(json.dumps(analysis or {}), candidate_text)
    if not facts:
        return []
    return await _persist_narrative_facts(
        candidate_id,
        facts,
        session_id=session_id,
        source_message_id=source_message_id,
        source_channel="vapi",
    )


def build_career_gap_vapi_vars(profile: dict) -> dict:
    """Format the Profile-owned gap result for the Vapi assistant contract."""
    gap = _deps().detect_employment_gap(profile)
    if not gap:
        return {
            "career_gap_detected": False,
            "career_gap_start": "",
            "career_gap_end": "",
            "career_gap_context": "",
        }
    return {
        "career_gap_detected": True,
        "career_gap_start": gap["previous_end_label"],
        "career_gap_end": gap["current_start_label"],
        "career_gap_context": (
            f"Gap between {gap['previous_label']} "
            f"(ended {gap['previous_end_label']}) and "
            f"{gap['current_label']} "
            f"(started {gap['current_start_label']})"
        ),
    }


class VoiceNote(BaseModel):
    role: str  # "assistant" | "user"
    text: str
    final: bool = True


class VoiceCandidateIntakeRequest(BaseModel):
    transcript: str
    voice_notes: list[VoiceNote] | None = None
    candidate_id: str  # validated server-side against DB
    vapi_call_id: str | None = None
    provider_event_id: str | None = None
    termination_reason: str | None = None
    transcript_revision: str | None = None


class VoiceCandidateIntakeProgressRequest(BaseModel):
    transcript: str | None = None
    voice_notes: list[VoiceNote] | None = None
    candidate_id: str
    vapi_call_id: str | None = None
    transcript_revision: str | None = None
    termination_reason: str | None = None

# ---------- Voice extraction prompt ----------

VOICE_EXTRACT_SYSTEM = (
    "You are an expert recruiter assistant. Extract structured cand"
    "idate information from this voice intake transcript.\nReturn ON"
    "LY valid JSON with these exact keys (omit keys where no inform"
    'ation was provided):\n{\n  "summary": "",\n  "role_preference_bio'
    '": "",\n  "skills": [],\n  "experience_years": null,\n  "availabi'
    'lity": "",\n  "remote_preference": "",\n  "preferred_industries"'
    ': [],\n  "employment_types": [],\n  "preferred_locations": [],\n '
    ' "expected_salary": "",\n  "willing_to_relocate": null,\n  "loca'
    'tion": "",\n  "country": "",\n  "country_code": "",\n  "preferred'
    '_roles": [],\n  "current_role": "",\n  "current_company": "",\n  '
    '"work_experience": [{"title":"","company":"","start_date":"","'
    'end_date":"","description":""}],\n  "projects": [{"title":"","d'
    'escription":"","technologies":[]}],\n  "education": [{"degree":'
    '"","institution":""}],\n  "certifications": [],\n  "additional_i'
    'nformation": "",\n  "confidence": 0.0\n}\nOnly include fields whe'
    "re the candidate actually provided information. Extract countr"
    "y and country_code only when the candidate explicitly states t"
    "heir country; never infer country from a city or state.\nDo NOT"
    ' invent or hallucinate information.\nFor "remote_preference", u'
    'se exactly one of "Remote", "Hybrid", "On-site", or "Flexible"'
    ' when stated. For "employment_types" use a list such as ["Full'
    '-time"] or ["Contract"]. "willing_to_relocate" must be true or'
    " false only when the candidate explicitly states it; otherwise"
    ' omit it.\nFor "opportunity_type", use "intern" only when the c'
    "andidate explicitly says they want an internship/internships. "
    'Use "jobs" when they explicitly say they want jobs or full-tim'
    "e work. Omit the key when they did not express this preference"
    "; never infer internship from being a fresher or from unrelate"
    "d context.\nFor work_experience start_date and end_date: extrac"
    't the exact month and year the candidate states (e.g. "January'
    ' 2025"). Use "Present" for end_date when the candidate says "t'
    'o present", "currently", or "till now". Leave start_date/end_d'
    'ate empty only when the candidate did not mention dates.\nFor "'
    'role_preference_bio": if the candidate mentions the type of ro'
    "les they are looking for or their career preferences, write a "
    'concise bio sentence capturing that preference (e.g. "Looking '
    'for Python Backend roles involving FastAPI and AI"). Do NOT in'
    "clude specific company names. Leave empty if no role preferenc"
    'e was mentioned.\nFor "certifications": extract ALL certificati'
    "on names the candidate mentions anywhere in the transcript, ev"
    'en if mentioned incidentally (e.g. "I have AWS certification",'
    ' "I am certified in PMP", "I hold a Google Cloud cert"). Each '
    "certification must be a separate string in the list. Do NOT om"
    'it certifications mentioned in passing.\nFor "education": a deg'
    "ree at/from a university or college is always Education. Captu"
    "re the degree and institution; never place it in certification"
    "s unless the candidate also explicitly states a certification."
    '\n"current_role" must be an actual job title, never a skill, te'
    'chnology, database, company, or date range. "location" must be'
    ' an actual geographic location or "Remote", never an education'
    '/employment date or timeline.\nFor "projects", extract only pro'
    "jects the candidate explicitly says they worked on or built. P"
    "reserve the stated project/product name, responsibilities, and"
    " technologies. Do not infer projects from general role duties,"
    " and do not create a title when none was stated.\nReturn only t"
    "he JSON object."
    "\n\nThese rules override anything above when they conflict:"
    '\n- "availability" means ONLY when the candidate can start work: a notice'
    ' period ("30 days notice", "2 months"), "Immediately", or a start date.'
    " Job-search status, offers in hand, openness to roles, and employment"
    ' types are NOT availability; put employment types in "employment_types"'
    ' and omit "availability" if no start timing was stated.'
    '\n- "expected_salary": copy the amount AND the period exactly as stated'
    ' ("1 lakh per month", "12 LPA"). Never convert monthly to annual or'
    " guess a period that was not said."
    "\n- work_experience: the user message may list the candidate's EXISTING"
    " RESUME ROLES. The conversation usually retells those same jobs. When the"
    " candidate talks about a job that is already listed, reuse its exact"
    " title and company so it merges instead of duplicating. Return a new"
    " role only for a distinct job the resume does not contain, and only"
    " when the candidate gave its employer (or said it was freelance) and"
    " when it started. One job is one entry: never split one job's story into"
    " several entries, and never repeat the same fact in different words."
    ' Keep each description to at most 3 short sentences of new facts.'
)


def _resume_roles_context(candidate: Any) -> str:
    """Summarize the saved roles so extraction can merge into them."""
    if not isinstance(candidate, dict):
        return ""
    lines = []
    for item in candidate.get("work_experience") or []:
        if not isinstance(item, dict):
            continue
        title = _normalize_profile_text(item.get("title") or item.get("role"))
        company = _normalize_profile_text(
            item.get("company") or item.get("company_name")
        )
        start = _normalize_profile_text(item.get("start_date") or item.get("startDate"))
        end = _normalize_profile_text(item.get("end_date") or item.get("endDate"))
        if not (title or company):
            continue
        period = " - ".join(part for part in (start, end) if part)
        lines.append(
            "- " + " | ".join(part for part in (title, company, period) if part)
        )
    return "\n".join(lines[:15])


def _clean_voice_availability(voice_data: dict) -> dict:
    """Drop an availability value that describes job search, not start timing."""
    if not isinstance(voice_data, dict):
        return voice_data
    value = _normalize_profile_text(voice_data.get("availability"))
    if not value or is_start_timing(value):
        return voice_data
    cleaned = dict(voice_data)
    cleaned.pop("availability", None)
    return cleaned


async def _extract_voice_info(
    transcript: str,
    candidate_id: str | None = None,
    vapi_call_id: str | None = None,
    endpoint: str = "/api/voice/candidate-intake",
    request_id: str | None = None,
    resume_roles: str = "",
) -> dict:
    """Use LLM to extract structured candidate info from voice transcript."""
    user_content = transcript[:8000]
    if resume_roles:
        user_content = (
            f"EXISTING RESUME ROLES:\n{resume_roles}\n\n"
            f"VOICE INTAKE TRANSCRIPT:\n{user_content}"
        )
    try:
        resp = await openai_client.chat.completions.create(
            model=SARVAM_MODEL,
            messages=[
                {"role": "system", "content": VOICE_EXTRACT_SYSTEM},
                {"role": "user", "content": user_content},
            ],
            temperature=0,
            response_format={"type": "json_object"},
            _telemetry={
                "workflow": "voice_info_extraction",
                "function_name": "_extract_voice_info",
                "candidate_id": candidate_id,
                "endpoint": endpoint,
                "vapi_call_id": vapi_call_id,
                "request_id": request_id,
            },
        )
        raw = resp.choices[0].message.content or "{}"
        return _sanitize_profile_field_mapping(json.loads(raw))
    except Exception as e:
        logger.warning("Voice extraction LLM failed: %s", e)
        return {}


def _validate_voice_current_employment(voice_data: dict, transcript: str) -> dict:
    """Keep current-job scalars only when the transcript supports present employment.

    Historical employers still remain available in work_experience; they must not
    override a valid resume current role merely because the extractor returned a
    role/company pair.
    """
    cleaned = dict(voice_data or {})
    if not (cleaned.get("current_role") or cleaned.get("current_company")):
        return cleaned

    evidence = _normalize_profile_text(transcript).lower()
    current_evidence = bool(
        re.search(
            "\\b(?:current(?:ly)?|present(?:ly)?|right now|working"
            " at|work at|employed at|current (?:role|job|position"
            "|company|employer))\\b",
            evidence,
        )
    )
    historical_evidence = bool(
        re.search(
            "\\b(?:previously|formerly|used to|worked at|had worke"
            "d at|past role|previous role)\\b",
            evidence,
        )
    )
    candidate_segments = (
        " ".join(
            re.findall(
                r"(?:candidate|user|answer)\s*:\s*([^\n]+)",
                evidence,
                flags=re.I,
            )
        )
        or evidence
    )
    candidate_current_evidence = bool(
        re.search(
            "\\b(?:current(?:ly)?|present(?:ly)?|right now|working"
            " at|work at|employed at)\\b",
            candidate_segments,
        )
    )
    historical_only = historical_evidence and not candidate_current_evidence
    if historical_only or not current_evidence:
        cleaned.pop("current_role", None)
        cleaned.pop("current_company", None)
    return cleaned


# ---------- Safe profile merge ----------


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


_CERTIFICATION_BOILERPLATE_WORDS = {
    "cert",
    "certificate",
    "certificates",
    "certification",
    "certifications",
    "certified",
    "course",
    "courses",
    "credential",
    "credentials",
    "training",
}

def _normalize_profile_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _normalize_profile_key(value: Any) -> str:
    return _normalize_profile_text(value).lower()


def _certification_relaxed_key(value: Any) -> str:
    text = re.sub(r"[^\w\s]+", " ", _normalize_profile_key(value))
    tokens = []
    for token in text.split():
        if token in _CERTIFICATION_BOILERPLATE_WORDS:
            continue
        # Credential names are frequently returned with small grammatical
        # differences ("solution"/"solutions", "architect"/"architects").
        # Canonicalize only these unambiguous forms instead of applying a
        # broad stemmer that could collapse unrelated vendor names.
        token = {
            "solutions": "solution",
            "architects": "architect",
        }.get(token, token)
        tokens.append(token)
    return " ".join(tokens) or text


_PLACEHOLDER_EXPERIENCE_TITLES = {
    "",
    "n/a",
    "na",
    "none",
    "not provided",
    "not specified",
    "unknown",
    "role not provided",
    "title not provided",
}


def _is_placeholder_experience_title(value: Any) -> bool:
    return _normalize_profile_key(value) in _PLACEHOLDER_EXPERIENCE_TITLES


def _looks_like_certification(value: Any) -> bool:
    text = _normalize_profile_key(value)
    return bool(
        re.search(
            "\\b(?:cert|certificate|certificates|certification|cer"
            "tifications|certified|course|courses|credential|cred"
            "entials|training|license|licence)\\b",
            text,
        )
    )


def _is_actual_certification(value: Any) -> bool:
    """Reject narrative claims while preserving concise named credentials."""
    cleaned = _normalize_profile_text(value)
    if not cleaned or len(cleaned) > 140 or len(cleaned.split()) > 16:
        return False
    if re.search(
        r"\b(?:i|i've|i have|my|been|am|was|learning|strengthening|studying|skills?)\b",
        cleaned,
        re.I,
    ):
        return False
    # Credentials normally carry a cert marker, a recognised designation, or
    # a vendor credential name.  This prevents prose from becoming a cert.
    return bool(
        _looks_like_certification(cleaned)
        or re.search(
            "\\b(?:pmp|cissp|scrum master|aws|azure|google cloud|o"
            "racle|salesforce|comptia)\\b",
            cleaned,
            re.I,
        )
    )




def _candidate_certification_sources(candidate: dict, extra: Any = None) -> list[str]:
    """Collect certifications from persisted sources and optional new values."""
    sources: list[Any] = []

    raw_data = _parse_raw_data(candidate.get("raw_data"))
    if isinstance(raw_data, dict):
        sources.extend(raw_data.get("certifications") or [])

    parsed_resume = _parse_raw_data(candidate.get("parsed_resume_json"))
    if isinstance(parsed_resume, dict):
        sources.extend(parsed_resume.get("certifications") or [])

    if isinstance(extra, list):
        sources.extend(extra)
    elif extra is not None:
        sources.append(extra)

    return _normalize_certifications(sources)


def _merge_certifications(existing: Any, new_items: Any) -> list[str]:
    """Merge certification lists with normalized de-duplication."""
    existing_items = existing if isinstance(existing, list) else []
    new_values = new_items if isinstance(new_items, list) else []
    return _normalize_certifications([*existing_items, *new_values])


def _skill_needs_certification_filter(skill_text: str, cert_text: str) -> bool:
    skill_key = _normalize_profile_key(skill_text)
    cert_key = _normalize_profile_key(cert_text)
    if skill_key == cert_key:
        return True

    skill_relaxed = _certification_relaxed_key(skill_text)
    cert_relaxed = _certification_relaxed_key(cert_text)
    if skill_relaxed != cert_relaxed:
        return False

    # Keep the filter conservative so we do not swallow unrelated skills like "Docker"
    # simply because a certificate is titled "Docker Course".
    return len(cert_relaxed.split()) >= 2


# This deliberately conservative vocabulary repairs historical values such as
# ``Node.jsFrontend Development`` without guessing at free-form skill phrases.
_CONCATENATED_SKILL_ALIASES = (
    ("Google Cloud Platform", "Google Cloud Platform"),
    ("Object-Oriented Programming", "Object-Oriented Programming"),
    ("Frontend Development", "Frontend Development"),
    ("Backend Development", "Backend Development"),
    ("Full Stack Development", "Full Stack Development"),
    ("AI Applications", "AI Applications"),
    ("Database Design", "Database Design"),
    ("Problem Solving", "Problem Solving"),
    ("Machine Learning", "Machine Learning"),
    ("Deep Learning", "Deep Learning"),
    ("Data Analysis", "Data Analysis"),
    ("Data Science", "Data Science"),
    ("Project Management", "Project Management"),
    ("Product Management", "Product Management"),
    ("Software Development", "Software Development"),
    ("React Native", "React Native"),
    ("React.js", "React.js"),
    ("React JS", "React.js"),
    ("Node.js", "Node.js"),
    ("Node JS", "Node.js"),
    ("TypeScript", "TypeScript"),
    ("JavaScript", "JavaScript"),
    ("PostgreSQL", "PostgreSQL"),
    ("MongoDB", "MongoDB"),
    ("Kubernetes", "Kubernetes"),
    ("FastAPI", "FastAPI"),
    ("Spring Boot", "Spring Boot"),
    ("REST APIs", "REST APIs"),
    ("GraphQL", "GraphQL"),
    ("Next.js", "Next.js"),
    ("HTML5", "HTML5"),
    ("Express.js", "Express.js"),
    ("ExpressJS", "Express.js"),
    ("Flask", "Flask"),
    ("CSS3", "CSS3"),
    ("Docker", "Docker"),
    ("Hibernate", "Hibernate"),
    ("Qdrant", "Qdrant"),
    ("Angular", "Angular"),
    ("Vue.js", "Vue.js"),
    ("Python", "Python"),
    ("Java", "Java"),
    ("SQL", "SQL"),
    ("C++", "C++"),
    ("C#", "C#"),
    ("AWS", "AWS"),
    ("Azure", "Azure"),
    ("Redis", "Redis"),
    ("MySQL", "MySQL"),
    ("PHP", "PHP"),
    ("AGI", "AGI"),
    ("CRM", "CRM"),
    ("Embeddings", "Embeddings"),
    ("Semantic Search", "Semantic Search"),
)
_CONCATENATED_SKILL_CANONICAL = {
    alias.casefold(): canonical for alias, canonical in _CONCATENATED_SKILL_ALIASES
}
_CONCATENATED_SKILL_PATTERN = re.compile(
    "|".join(
        re.escape(alias)
        for alias, _ in sorted(
            _CONCATENATED_SKILL_ALIASES, key=lambda item: len(item[0]), reverse=True
        )
    ),
    re.IGNORECASE,
)

# Spaces are meaningful inside skill names, but lost separators can be safely
# recovered around technical tokens (acronyms/versioned names and camel-cased
# product names). The surrounding words remain one phrase.
_LEGACY_TECHNICAL_SKILL_START = re.compile(
    r"(?<![A-Za-z0-9+#.])(?:[A-Z]{2,}\d*|[A-Z][A-Za-z]*[a-z][A-Z][A-Za-z0-9+#.]*)\b"
)


def _split_legacy_technical_boundaries(text_value: str) -> list[str]:
    """Recover lost legacy separators without treating ordinary spaces as delimiters."""
    starts = list(_LEGACY_TECHNICAL_SKILL_START.finditer(text_value))
    if len(starts) < 2:
        return [text_value]
    parts = [
        text_value[match.start() : next_match.start()].strip()
        for match, next_match in itertools.pairwise(starts)
    ]
    parts.append(text_value[starts[-1].start() :].strip())
    recovered: list[str] = []
    for part in parts:
        # Keep a trailing title-cased phrase together (e.g. "Computer Vision")
        # while separating it from the preceding technical token.
        trailing_phrase = re.fullmatch(
            "((?:[A-Z]{2,}\\d*|[A-Z][A-Za-z]*[a-z][A-Z][A-Za-z0-9+"
            "#.]*))\\s+([A-Z][a-z]+(?:\\s+[A-Z][a-z]+)+)",
            part,
        )
        if trailing_phrase:
            recovered.extend([trailing_phrase.group(1), trailing_phrase.group(2)])
        elif part:
            recovered.append(part)
    return recovered


def _split_skill_value(value: Any) -> list[str]:
    """Turn a skill value into individual skills without splitting phrases."""
    if isinstance(value, dict):
        value = value.get("name")
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [part for item in value for part in _split_skill_value(item)]
    text_value = _normalize_profile_text(value)
    if not text_value:
        return []
    # Preserve a complete, known multi-word alias before attempting structural
    # legacy repair (for example, ``Node JS`` is one skill, not two acronyms).
    if text_value.casefold() in _CONCATENATED_SKILL_CANONICAL:
        return [_CONCATENATED_SKILL_CANONICAL[text_value.casefold()]]
    # Slash is intentionally not a delimiter: it is meaningful in CI/CD.
    pieces = [
        piece.strip()
        for piece in re.split(r"[,;|\n\r\u2022]+", text_value)
        if piece.strip()
    ]
    if len(pieces) != 1:
        return [part for piece in pieces for part in _split_skill_value(piece)]
    matches = list(_CONCATENATED_SKILL_PATTERN.finditer(text_value))
    # Split only a complete sequence of known skills. This supports values with
    # spaces or no delimiter while preserving unknown legitimate phrases.
    if (
        len(matches) >= 2
        and not _CONCATENATED_SKILL_PATTERN.sub("", text_value).strip()
    ):
        return [
            _CONCATENATED_SKILL_CANONICAL[match.group(0).casefold()]
            for match in matches
        ]
    return _split_legacy_technical_boundaries(text_value)


_SKILL_PROSE_PATTERN = re.compile(
    r"\b(?:i|i'm|im|my|looking|seek(?:ing)?|want|prefer|interested|role|roles|"
    r"worked|built|developed|implemented|learn(?:ing|ed)?|strengthen(?:ing|ed)?|"
    r"experience|responsible|responsibilities|contribute|projects|grow|real-world)\b",
    re.IGNORECASE,
)

_NON_SKILL_FRAGMENTS = {
    "network",
    "attack",
    "sprint",
    "backend databases",
    "java frameworks",
    "javaops",
}


def _is_real_skill_value(value: Any) -> bool:
    """Accept a compact skill/technology label, never a candidate sentence."""
    cleaned = _normalize_profile_text(value)
    if not cleaned or len(cleaned) > 80 or _SKILL_PROSE_PATTERN.search(cleaned):
        return False
    if cleaned.casefold() in _NON_SKILL_FRAGMENTS:
        return False
    if cleaned.casefold() in _CONCATENATED_SKILL_CANONICAL:
        return True
    # Retain compact, explicitly supplied labels (including transferable skills)
    # while rejecting sentence-like fragments and accidental concatenations.
    return len(cleaned.split()) <= 5 and not re.search(
        r"[.!?]|\b(?:and|with|for)\b.*\b(?:and|with|for)\b", cleaned, re.I
    )






_EXPERIENCE_TITLE_STOPWORDS = {
    "and",
    "for",
    "in",
    "of",
    "on",
    "the",
    "to",
    "with",
}


def _experience_text_tokens(value: Any) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9+#.]+", _normalize_profile_key(value))
        if token and token not in _EXPERIENCE_TITLE_STOPWORDS
    }


def _experience_text_key(value: Any) -> str:
    return re.sub(r"[^\w\s+#.]+", " ", _normalize_profile_key(value))


def _experience_text_matches(existing: Any, new: Any) -> bool:
    existing_text = _normalize_profile_text(existing)
    new_text = _normalize_profile_text(new)
    if not existing_text or not new_text:
        return False

    existing_key = _experience_text_key(existing_text)
    new_key = _experience_text_key(new_text)
    if existing_key == new_key:
        return True
    if existing_key in new_key or new_key in existing_key:
        return True

    existing_tokens = _experience_text_tokens(existing_text)
    new_tokens = _experience_text_tokens(new_text)
    if not existing_tokens or not new_tokens:
        return False

    overlap = existing_tokens & new_tokens
    smallest = min(len(existing_tokens), len(new_tokens))
    largest = max(len(existing_tokens), len(new_tokens))
    return (
        len(overlap) >= smallest
        and len(overlap) >= 2
        or (len(overlap) >= 2 and len(overlap) / largest >= 0.66)
    )


def _experience_company_matches(existing: Any, new: Any) -> bool:
    """Match employer spelling/punctuation variants without broad fuzzy joins."""
    if _experience_text_matches(existing, new):
        return True
    existing_tokens = _experience_text_tokens(existing)
    new_tokens = _experience_text_tokens(new)
    shared_tokens = existing_tokens & new_tokens
    if len(shared_tokens) >= 2 and shared_tokens:
        # Preserve the company guard while tolerating an LLM typo in one token
        # or a suffix such as "I" versus "One".
        if len(shared_tokens) / min(len(existing_tokens), len(new_tokens)) >= 0.5:
            return True
    existing_compact = re.sub(r"[^a-z0-9]", "", _normalize_profile_key(existing))
    new_compact = re.sub(r"[^a-z0-9]", "", _normalize_profile_key(new))
    if not existing_compact or not new_compact:
        return False
    return (
        min(len(existing_compact), len(new_compact)) >= 6
        and SequenceMatcher(None, existing_compact, new_compact).ratio() >= 0.86
    )


def _parse_experience_window(item: dict) -> tuple[int | None, int | None, bool]:
    start = _parse_experience_date(
        item.get("start_date") or item.get("startDate"), "start"
    )
    end = _parse_experience_date(item.get("end_date") or item.get("endDate"), "end")
    open_ended = _is_open_ended_experience_value(
        item.get("end_date") or item.get("endDate")
    )

    dates_text = _normalize_experience_text(
        item.get("dates") or item.get("duration") or ""
    )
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

    return start, end, open_ended


def _timeline_periods_overlap(first: dict, second: dict) -> bool:
    """Return whether two dated profile records occupy overlapping time."""
    first_start, first_end, first_open = _parse_experience_window(first)
    second_start, second_end, second_open = _parse_experience_window(second)
    if first_start is None or second_start is None:
        return False
    first_end = (
        first_end if first_end is not None else (2**63 - 1 if first_open else None)
    )
    second_end = (
        second_end if second_end is not None else (2**63 - 1 if second_open else None)
    )
    if first_end is None or second_end is None:
        return False
    return first_start <= second_end and second_start <= first_end


def _timeline_collision(
    existing: Any,
    incoming: Any,
    field: str,
) -> tuple[dict, dict] | None:
    """Find the first dated collision before a new profile record is saved."""
    existing_items = existing if isinstance(existing, list) else []
    incoming_items = incoming if isinstance(incoming, list) else []
    for new_item in incoming_items:
        if not isinstance(new_item, dict):
            continue
        for old_item in existing_items:
            if not isinstance(old_item, dict) or not _timeline_periods_overlap(
                old_item, new_item
            ):
                continue
            # Same logical record is an update/enrichment, not a collision.
            if field == "work_experience":
                same_record = _experience_text_matches(
                    old_item.get("company") or old_item.get("company_name"),
                    new_item.get("company") or new_item.get("company_name"),
                ) and _experience_text_matches(
                    old_item.get("title") or old_item.get("role"),
                    new_item.get("title") or new_item.get("role"),
                )
            else:
                same_record = _experience_text_matches(
                    old_item.get("institution") or old_item.get("school"),
                    new_item.get("institution") or new_item.get("school"),
                ) and _experience_text_matches(
                    old_item.get("degree") or old_item.get("field_of_study"),
                    new_item.get("degree") or new_item.get("field_of_study"),
                )
            if not same_record:
                return old_item, new_item
    for index, first in enumerate(incoming_items):
        if not isinstance(first, dict):
            continue
        for second in incoming_items[index + 1 :]:
            if isinstance(second, dict) and _timeline_periods_overlap(first, second):
                return first, second
    return None


def _experience_entries_compatible(existing: dict, new_item: dict) -> bool:
    existing_title = _normalize_profile_text(
        existing.get("title") or existing.get("role") or ""
    )
    new_title = _normalize_profile_text(
        new_item.get("title") or new_item.get("role") or ""
    )
    existing_company = _normalize_profile_text(
        existing.get("company") or existing.get("company_name") or ""
    )
    new_company = _normalize_profile_text(
        new_item.get("company") or new_item.get("company_name") or ""
    )

    # A named employer is part of a job's identity.  Do not use title similarity to
    # merge two records with different companies: that can attach one employer's
    # resume description to a voice-reported job at another employer.
    if existing_company and new_company:
        ec_key = _normalize_profile_key(existing_company)
        nc_key = _normalize_profile_key(new_company)
        if ec_key != nc_key and not _experience_company_matches(
            existing_company, new_company
        ):
            return False
    if (
        existing_title
        and new_title
        and not _experience_text_matches(existing_title, new_title)
        and not (
            _is_placeholder_experience_title(existing_title)
            or _is_placeholder_experience_title(new_title)
        )
    ):
        return False

    existing_start, existing_end, existing_open_ended = _parse_experience_window(
        existing
    )
    new_start, new_end, new_open_ended = _parse_experience_window(new_item)

    existing_has_dates = (
        existing_start is not None or existing_end is not None or existing_open_ended
    )
    new_has_dates = new_start is not None or new_end is not None or new_open_ended

    if not existing_has_dates or not new_has_dates:
        return True

    if (
        existing_start is not None
        and existing_end is not None
        and new_start is not None
        and new_end is not None
    ):
        return not (existing_end < new_start or new_end < existing_start)

    # Resume parsers and Voice Intake often report the same range at different
    # precision (for example, "2022 - 2024" versus "Jan 2022 - Jun 2024").
    # Do not require the normalized timestamps to be byte-for-byte equal when
    # the two complete ranges overlap.  For partial ranges, a conflicting known
    # boundary still represents a distinct stint at the same employer/role.
    if (
        existing_start is not None
        and new_start is not None
        and existing_start != new_start
    ):
        return False

    if existing_end is not None and new_end is not None and existing_end != new_end:
        return False

    return True


def _experience_match_score(existing: dict, new_item: dict) -> int:
    if not _experience_entries_compatible(existing, new_item):
        return -1

    score = 0
    existing_title = _normalize_profile_text(
        existing.get("title") or existing.get("role") or ""
    )
    new_title = _normalize_profile_text(
        new_item.get("title") or new_item.get("role") or ""
    )
    existing_company = _normalize_profile_text(
        existing.get("company") or existing.get("company_name") or ""
    )
    new_company = _normalize_profile_text(
        new_item.get("company") or new_item.get("company_name") or ""
    )

    if existing_company and new_company:
        if _experience_company_matches(existing_company, new_company):
            score += 5
        elif existing_company == new_company:
            score += 6

    if existing_title and new_title:
        if _is_placeholder_experience_title(existing_title) or _is_placeholder_experience_title(new_title):
            pass
        elif _experience_text_matches(existing_title, new_title):
            score += 5
        elif existing_title == new_title:
            score += 6

    existing_start, existing_end, existing_open_ended = _parse_experience_window(
        existing
    )
    new_start, new_end, new_open_ended = _parse_experience_window(new_item)
    if existing_start is not None and new_start is not None:
        if existing_start == new_start:
            score += 3
        else:
            score += 1
    if existing_end is not None and new_end is not None:
        if existing_end == new_end:
            score += 2
        else:
            score += 1
    if existing_open_ended and new_open_ended:
        score += 2
    if (
        existing_start is not None or existing_end is not None or existing_open_ended
    ) and (new_start is not None or new_end is not None or new_open_ended):
        score += 1

    return score


def _synthesized_experience_dates(entry: dict) -> str:
    start_label = _normalize_profile_text(
        entry.get("start_date") or entry.get("startDate")
    )
    if not start_label:
        return ""
    end_label = _normalize_profile_text(entry.get("end_date") or entry.get("endDate"))
    # Keep this ASCII because the standard ReportLab Helvetica font is used.
    return " - ".join(filter(None, [start_label, end_label or "Present"]))


def _dedupe_experience_description(value: Any) -> str:
    """Keep each fact once, treating reworded repeats as the same fact."""
    return dedupe_description(value)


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

    if field == "title":
        existing_placeholder = _is_placeholder_experience_title(existing_value)
        new_placeholder = _is_placeholder_experience_title(new_value)
        if existing_placeholder and not new_placeholder:
            target[field] = new_value
            return
        if new_placeholder:
            # Never replace a useful role with parser filler such as
            # "Role not provided".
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
    existing_level = _education_level(existing.get("degree"))
    incoming_level = _education_level(incoming.get("degree"))
    return bool(
        existing_level and incoming_level and existing_level == incoming_level
    )


def _existing_profile_list(candidate: dict, field: str) -> list:
    """Read a list field from its canonical profile source."""
    direct = candidate.get(field)
    if isinstance(direct, list) and direct:
        return direct
    prefs = candidate.get("_prefs_row") or {}
    if isinstance(prefs, dict) and isinstance(prefs.get(field), list):
        return prefs[field]
    raw = _parse_raw_data(candidate.get("raw_data"))
    aliases = {
        "preferred_locations": ("preferred_locations", "location_preferences"),
        "preferred_industries": ("preferred_industries", "target_industries"),
    }
    for key in aliases.get(field, (field,)):
        value = raw.get(key)
        if isinstance(value, list):
            return value
    return []


def _duplicate_profile_record(
    candidate: dict, field: str, incoming: dict
) -> tuple[int, dict] | None:
    """Find an existing record that the candidate may be updating."""
    records = candidate.get(field) or []
    for index, row in enumerate(records):
        if not isinstance(row, dict):
            continue
        if field == "education" and _same_education_level(row, incoming):
            return index, row
        if field == "work_experience":
            existing_company = _normalize_profile_key(row.get("company"))
            incoming_company = _normalize_profile_key(incoming.get("company"))
            existing_title = _normalize_profile_key(row.get("title"))
            incoming_title = _normalize_profile_key(incoming.get("title"))
            same_company = bool(
                existing_company
                and incoming_company
                and existing_company == incoming_company
            )
            same_title = bool(
                existing_title and incoming_title and existing_title == incoming_title
            )
            # A repeat employer is potentially an update or another role at
            # the same company. Both cases require the candidate to choose;
            # neither may be appended silently.
            if same_company or (same_title and not incoming_company):
                return index, row
        if field == "projects" and _normalize_profile_key(
            row.get("title")
        ) == _normalize_profile_key(incoming.get("title")):
            return index, row
    return None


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
            (
                _certification_relaxed_key(item)
                if field == "certifications"
                else _normalize_profile_key(item)
            ): str(item)
            for item in existing
            if (
                _certification_relaxed_key(item)
                if field == "certifications"
                else _normalize_profile_key(item)
            )
        }
        for item in incoming:
            key = (
                _certification_relaxed_key(item)
                if field == "certifications"
                else _normalize_profile_key(item)
            )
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










def _availability_to_notice_period(availability: Any) -> str:
    """Map the extracted availability answer onto the preferences schema."""
    if not isinstance(availability, str):
        return ""
    return availability.strip()


@asynccontextmanager
async def _preference_session(existing_db: Any = None):
    if existing_db is not None:
        yield existing_db
        return
    async with SessionLocal() as db:
        async with db.begin():
            yield db


@asynccontextmanager
async def _profile_update_transaction(db: Any):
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


# Each profile change pushes the refresh this far out, so a burst of chat
# edits produces one re-match instead of several discarded ones.
MATCHING_REFRESH_DEBOUNCE_SECONDS = 8


async def _increment_matching_profile_revision(db: Any, candidate_id: str) -> None:
    """Atomically invalidate recommendation freshness for one profile change."""
    result = await db.execute(
        text("""
            UPDATE candidates
            SET matching_profile_revision = COALESCE(matching_profile_revision, 0) + 1,
                last_full_recommendation_refresh_at = NULL,
                last_full_recommendation_revision = NULL
            WHERE id = :cid
            RETURNING matching_profile_revision
        """),
        {"cid": candidate_id},
    )
    mappings = getattr(result, "mappings", None)
    revision_row = mappings().fetchone() if mappings is not None else None
    if revision_row is None and mappings is None:
        # Narrow compatibility for legacy in-process test doubles that only
        # record statements; real SQLAlchemy results always expose mappings().
        return
    if not revision_row:
        raise RuntimeError(f"candidate revision update matched no rows: {candidate_id}")
    new_revision = int(revision_row["matching_profile_revision"])
    await db.execute(
        text("""
            INSERT INTO candidate_recommendation_refresh_retries
                (candidate_id, target_revision, status, attempt_count,
                 next_retry_at, last_error, updated_at)
            VALUES (:cid, :revision, 'pending', 0,
                    now() + :debounce * interval '1 second', NULL, now())
            ON CONFLICT (candidate_id) DO UPDATE
            SET target_revision = EXCLUDED.target_revision,
                status = 'pending', attempt_count = 0,
                next_retry_at = EXCLUDED.next_retry_at, last_error = NULL,
                claim_token = NULL, claimed_at = NULL,
                completed_at = NULL, updated_at = now()
            WHERE candidate_recommendation_refresh_retries.target_revision
                  < EXCLUDED.target_revision
        """),
        {
            "cid": candidate_id,
            "revision": new_revision,
            "debounce": MATCHING_REFRESH_DEBOUNCE_SECONDS,
        },
    )


def _recommendation_timestamp_is_stale(
    timestamp: datetime | None, *, now: datetime | None = None
) -> bool:
    """Return whether a persisted full-refresh timestamp is older than 24h."""
    if timestamp is None:
        return True
    current = now or datetime.now(UTC)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    return current - timestamp > timedelta(hours=24)


async def _persist_voice_intake_profile_state(
    candidate_id: str,
    candidate: dict,
    voice_data: dict,
    voice_intake_state: dict,
) -> dict:
    """
    Persist the canonical profile, preferences, and voice intake resume in sync.

    The same helper is used by both the final intake endpoint and the progress
    endpoint so repeated cumulative submissions remain idempotent.
    """
    # A missing profile payload means there is nothing canonical to merge yet.
    # Keep the save path valid and let the voice data establish the profile.
    candidate = candidate if isinstance(candidate, dict) else {}
    voice_data = _clean_voice_availability(_sanitize_profile_field_mapping(voice_data))
    correction_updates = voice_data.pop("_correction_updates", {})
    merged = _merge_voice_into_profile(candidate, voice_data)
    for field, value in correction_updates.items():
        merged[field] = value
    existing_raw_for_revision = _parse_raw_data(candidate.get("raw_data"))
    matching_changed = any(
        merged.get(field) != candidate.get(field)
        for field in (
            "current_role",
            "current_company",
            "location",
            "experience_years",
            "skills",
            "work_experience",
            "education",
            "opportunity_type",
        )
    ) or any(
        (
            _normalize_employment_types(voice_data.get(field) or [])
            != _normalize_employment_types(existing_raw_for_revision.get(field) or [])
        )
        if field == "employment_types"
        else (
            _normalize_preference_list(voice_data.get(field))
            != _normalize_preference_list(existing_raw_for_revision.get(field))
        )
        for field in (
            "preferred_roles",
            "preferred_locations",
            "preferred_industries",
            "employment_types",
        )
        if voice_data.get(field)
    )

    update_params: dict[str, Any] = {"cid": candidate_id}
    set_clauses: list[str] = []

    for field, col in [
        ("summary", "summary"),
        ("current_role", '"current_role"'),
        ("current_company", "current_company"),
        ("location", "location"),
    ]:
        if merged.get(field) != candidate.get(field):
            set_clauses.append(f"{col} = :{field}")
            update_params[field] = merged[field]

    if merged.get("experience_years") != candidate.get("experience_years"):
        set_clauses.append("experience_years = :experience_years")
        update_params["experience_years"] = merged.get("experience_years")

    for field in ("skills", "work_experience", "education"):
        if merged.get(field) != candidate.get(field):
            set_clauses.append(f"{field} = CAST(:{field} AS json)")
            update_params[field] = json.dumps(merged.get(field) or [])

    candidate_opportunity_type = _normalize_candidate_opportunity_type(
        merged.get("opportunity_type")
    )
    existing_candidate_opportunity_type = _normalize_candidate_opportunity_type(
        candidate.get("opportunity_type")
    )
    if (
        candidate_opportunity_type
        and candidate_opportunity_type != existing_candidate_opportunity_type
    ):
        set_clauses.append("opportunity_type = :opportunity_type")
        update_params["opportunity_type"] = candidate_opportunity_type

    merged_raw = merged.get("raw_data") or {}
    # The canonical profile intentionally merges resume and intake fields.
    # Save the intake extraction separately so the onboarding recap can remain
    # grounded only in what the candidate said, including after a refresh.
    merged_raw["voice_intake_summary"] = {
        **(voice_data if isinstance(voice_data, dict) else {}),
        "voice_intake_resume": voice_intake_state,
    }
    merged_raw["voice_intake"] = voice_intake_state
    # Store only direct candidate assertions of having used a skill that was
    # already present before this intake.  The extracted voice skills and
    # project technology lists remain claimed/corroborated evidence.
    voice_usage_text = "\n".join(
        _normalize_profile_text(turn.get("answer"))
        for turn in (voice_intake_state.get("completed_turns") or [])
        if isinstance(turn, dict)
    )
    merged_raw = _append_demonstrated_skill_evidence(
        merged_raw, candidate.get("skills") or [], voice_usage_text, "eve_voice"
    )
    set_clauses.append("raw_data = CAST(:raw_data AS jsonb)")
    update_params["raw_data"] = json.dumps(merged_raw)

    set_clauses.append("updated_at = now()")
    set_clauses.append("updated_by_source = 'eve_voice'")
    async with SessionLocal() as db:
        await db.execute(
            text(f"UPDATE candidates SET {', '.join(set_clauses)} WHERE id = :cid"),
            update_params,
        )
        if matching_changed:
            await _increment_matching_profile_revision(db, candidate_id)
        await _upsert_candidate_preferences(candidate_id, voice_data, db=db)
        if voice_intake_state.get("status") == "completed":
            revision_result = await db.execute(
                text(
                    "SELECT matching_profile_revision FROM candidates "
                    "WHERE id = :cid FOR UPDATE"
                ),
                {"cid": candidate_id},
            )
            target_revision = int(revision_result.scalar() or 0)
            await _schedule_matching_refresh_in_transaction(
                db, candidate_id, target_revision
            )
        await db.commit()

    await profile_cache.invalidate(candidate_id)

    return merged



# ---------- Voice intake endpoint ----------

_VOICE_TIMING_EVENTS = frozenset(
    {
        "request_started",
        "analysis_finished",
        "extraction_finished",
        "profile_persisted",
        "request_finished",
    }
)
_VOICE_TIMING_ENDPOINTS = frozenset(
    {
        "/api/voice/candidate-intake",
        "/api/voice/candidate-intake/progress",
    }
)
_VOICE_TIMING_OUTCOMES = frozenset({"duplicate", "stale"})
_VOICE_TIMING_SOURCES = frozenset({"browser", "provider_webhook"})
_VOICE_TIMING_STATUSES = frozenset({"in_progress", "completed"})
_VOICE_VAPI_CALL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_VOICE_TRANSCRIPT_REVISION_RE = re.compile(r"[0-9]{1,9}")


def _safe_voice_request_id(value: Any) -> str:
    """Accept only canonical UUID request IDs; otherwise create an opaque server ID."""
    if isinstance(value, str) and len(value) <= 36:
        try:
            return str(uuid.UUID(value))
        except (ValueError, AttributeError, TypeError):
            pass
    return str(uuid.uuid4())


def _safe_voice_vapi_call_id(value: Any) -> str | None:
    if isinstance(value, str) and _VOICE_VAPI_CALL_ID_RE.fullmatch(value):
        return value
    return None


def _safe_voice_transcript_revision(value: Any) -> str | None:
    if isinstance(value, str) and _VOICE_TRANSCRIPT_REVISION_RE.fullmatch(value):
        return value
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= 999_999_999
    ):
        return str(value)
    return None


def _voice_intake_timing(
    event: str,
    *,
    request_id: str,
    vapi_call_id: str | None,
    transcript_revision: str | None,
    endpoint: str,
    duration_ms: float | None = None,
    source: str | None = None,
    outcome: str | None = None,
    intake_status: str | None = None,
) -> None:
    """Emit fixed, metadata-only Voice Intake timing fields."""
    if event not in _VOICE_TIMING_EVENTS or endpoint not in _VOICE_TIMING_ENDPOINTS:
        return
    fields = {
        "event": event,
        "request_id": _safe_voice_request_id(request_id),
        "endpoint": endpoint,
    }
    safe_call_id = _safe_voice_vapi_call_id(vapi_call_id)
    safe_revision = _safe_voice_transcript_revision(transcript_revision)
    if safe_call_id is not None:
        fields["vapi_call_id"] = safe_call_id
    if safe_revision is not None:
        fields["transcript_revision"] = safe_revision
    if source in _VOICE_TIMING_SOURCES:
        fields["source"] = source
    if outcome in _VOICE_TIMING_OUTCOMES:
        fields["outcome"] = outcome
    if intake_status in _VOICE_TIMING_STATUSES:
        fields["intake_status"] = intake_status
    if (
        isinstance(duration_ms, (int, float))
        and not isinstance(duration_ms, bool)
        and duration_ms >= 0
    ):
        fields["duration_ms"] = round(duration_ms, 1)
    logger.info("[voice-intake-timing] %s", json.dumps(fields, sort_keys=True))


async def candidate_voice_intake(
    request: VoiceCandidateIntakeRequest,
    authorization: str | None = Header(default=None),
    x_request_id: str | None = Header(default=None, alias="X-Request-ID"),
):
    async with _voice_intake_gate.hold(request.candidate_id):
        return await _candidate_voice_intake(
            request, authorization=authorization, x_request_id=x_request_id
        )


async def _candidate_voice_intake(
    request: VoiceCandidateIntakeRequest,
    authorization: str | None = None,
    x_request_id: str | None = None,
):
    """
    Receive voice intake transcript, extract structured info, merge into candidate profile.
    candidate_id is validated against the DB — never trusted blindly from the browser.
    """
    # Request validation must precede every candidate/database or transcript
    # processing operation.  In particular, do not let an empty submission
    # reach the database-backed candidate lookup.
    request_id = _safe_voice_request_id(x_request_id)
    timing_vapi_call_id = _safe_voice_vapi_call_id(request.vapi_call_id)
    timing_revision = _safe_voice_transcript_revision(request.transcript_revision)
    endpoint = "/api/voice/candidate-intake"
    started = time.monotonic()
    _voice_intake_timing(
        "request_started",
        request_id=request_id,
        vapi_call_id=timing_vapi_call_id,
        transcript_revision=timing_revision,
        endpoint=endpoint,
        source="provider_webhook" if request.provider_event_id else "browser",
    )
    if not request.transcript or not request.transcript.strip():
        raise HTTPException(status_code=400, detail="Transcript is empty.")
    transcript = request.transcript.strip()
    _authorize_candidate(request.candidate_id, authorization)

    # Reject malformed UUIDs before they reach the database driver (which may
    # otherwise surface a cast error as an internal server error).
    try:
        uuid.UUID(str(request.candidate_id))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=422, detail="Invalid candidate_id") from None

    # 1. Validate candidate exists only after cheap request validation.
    candidate = await _get_candidate_row(request.candidate_id)

    # 2. Idempotency. The browser and the Vapi webhook can both submit the
    # same call with slightly different transcripts. A call is identified by
    # its Vapi call id: a submission that is not longer than what is already
    # stored for that call is a duplicate. Without a call id, an identical
    # transcript within ten minutes is a duplicate.
    call_id = timing_vapi_call_id
    async with SessionLocal() as db:
        if call_id:
            dup = await db.execute(
                text("""
                    SELECT id FROM candidate_voice_intakes
                    WHERE candidate_id = :cid
                      AND (vapi_call_id = :call_id
                           OR (md5(transcript) = md5(:transcript)
                               AND created_at > now() - interval '10 minutes'))
                      AND length(transcript) >= length(:transcript)
                    LIMIT 1
                """),
                {"cid": request.candidate_id, "call_id": call_id, "transcript": transcript},
            )
        else:
            dup = await db.execute(
                text("""
                    SELECT id FROM candidate_voice_intakes
                    WHERE candidate_id = :cid
                      AND md5(transcript) = md5(:transcript)
                      AND created_at > now() - interval '10 minutes'
                    LIMIT 1
                """),
                {"cid": request.candidate_id, "transcript": transcript},
            )
        if dup.fetchone():
            logger.info("Duplicate voice intake ignored")
            _voice_intake_timing(
                "request_finished",
                request_id=request_id,
                vapi_call_id=timing_vapi_call_id,
                transcript_revision=timing_revision,
                endpoint=endpoint,
                duration_ms=(time.monotonic() - started) * 1000,
                outcome="duplicate",
            )
            return {"status": "duplicate", "candidate_id": request.candidate_id}

    # 3. Persist intake record (status=pending)
    intake_id = str(uuid.uuid4())
    voice_notes = _normalize_voice_notes(request.voice_notes, transcript)
    async with SessionLocal() as db:
        await db.execute(
            text(
                """
                INSERT INTO candidate_voice_intakes
                    (id, candidate_id, transcript, voice_notes, status, created_at,
                     vapi_call_id)
                VALUES (:id, :cid, :transcript, CAST(:notes AS jsonb), 'processing',
                        now(), :call_id)
                """
            ),
            {
                "id": intake_id,
                "cid": request.candidate_id,
                "transcript": transcript,
                "notes": json.dumps(voice_notes),
                "call_id": call_id,
            },
        )
        await db.commit()

    existing_candidate = await _get_candidate_row(request.candidate_id)
    existing_raw = _parse_raw_data(existing_candidate.get("raw_data"))
    existing_vi = _parse_raw_data(existing_raw.get("voice_intake"))
    completed_turns, pending_question = _voice_intake_turn_pairs(
        voice_notes, transcript
    )
    stage_started = time.monotonic()
    llm_analysis = await _llm_analyze_intake(
        existing_candidate,
        completed_turns,
        pending_question,
        # The idempotency lookup above has already ruled out an exact
        # duplicate.  A new transcript must be evaluated on its own rather
        # than inheriting the previous request's active question/status.
        authoritative_next_question="",
        vapi_call_id=timing_vapi_call_id,
        endpoint=endpoint,
        request_id=request_id,
    )
    try:
        await _persist_voice_narrative_facts(
            request.candidate_id,
            llm_analysis,
            completed_turns,
            session_id=timing_vapi_call_id,
            source_message_id=request_id,
        )
    except Exception as fact_error:
        logger.warning("[voice-facts] persistence failed: %s", fact_error)
        if _is_explicit_correction_message(transcript):
            raise RuntimeError("correction fact persistence failed") from fact_error
    _voice_intake_timing(
        "analysis_finished",
        request_id=request_id,
        vapi_call_id=timing_vapi_call_id,
        transcript_revision=timing_revision,
        endpoint=endpoint,
        duration_ms=(time.monotonic() - stage_started) * 1000,
    )
    voice_intake_state = _build_voice_intake_resume_from_notes(
        voice_notes,
        transcript,
        existing_vi,
        candidate_profile=existing_candidate,
        llm_analysis=llm_analysis,
    )
    # Progress persistence is the canonical state writer.  Final processing
    # may use a different LLM pass for extraction, but must not replace its
    # canonical next question with spoken wording.
    if voice_intake_state.get("status") != "completed" and _clean_str(
        existing_vi.get("next_question")
    ):
        voice_intake_state["next_question"] = existing_vi["next_question"]

    genuinely_new_completed_transcript = (
        bool(voice_intake_state.get("completed_turns"))
        and bool(existing_vi.get("completed_turns"))
        and not pending_question
        and voice_intake_state.get("completed_turns")
        != existing_vi.get("completed_turns")
    )
    # Vapi sends its end-of-call report for every call, including one cut
    # short by a power cut, a closed tab or a refresh. That report says
    # nothing about whether the candidate chose to finish, so it must not
    # close an open intake (the candidate resumes from the open question)
    # and must not reopen one the candidate already finished.
    from_provider_report = bool(request.provider_event_id)
    if (
        from_provider_report
        and str(existing_vi.get("status") or "").lower() == "completed"
    ):
        voice_intake_state["status"] = "completed"
        voice_intake_state["current_question"] = None
        voice_intake_state["next_question"] = None
        voice_intake_state["has_open_question"] = False
    # Vapi retries a failed report for up to 30 minutes, and failed reports
    # are retried here too, so a report can arrive after the candidate has
    # rejoined and moved on in a newer call. Such a report still adds its
    # answers, but the newer call owns the open question: taking the old
    # call's last question would make the next call ask it again.
    stored_call_id = _clean_str(existing_vi.get("vapi_call_id"))
    report_from_older_call = (
        from_provider_report
        and bool(call_id)
        and bool(stored_call_id)
        and stored_call_id != call_id
        and str(existing_vi.get("status") or "").lower() != "completed"
    )
    if report_from_older_call:
        for key in (
            "status",
            "current_question",
            "next_question",
            "has_open_question",
        ):
            if key in existing_vi:
                voice_intake_state[key] = existing_vi.get(key)
        voice_intake_state["vapi_call_id"] = stored_call_id
        if existing_vi.get("transcript_revision") is not None:
            voice_intake_state["transcript_revision"] = existing_vi[
                "transcript_revision"
            ]
    elif call_id:
        voice_intake_state["vapi_call_id"] = call_id
    if genuinely_new_completed_transcript and not from_provider_report:
        # Turn merging is intentionally cumulative, but it is not transcript
        # identity.  Once the exact raw-transcript duplicate check above has
        # accepted this request as new, a completed LLM result with changed
        # canonical turns must not be reopened by the previous resume's stale
        # question.
        voice_intake_state["status"] = "completed"
        voice_intake_state["current_question"] = None
        voice_intake_state["next_question"] = None
        voice_intake_state["has_open_question"] = False
    if request.termination_reason and request.termination_reason != "completed":
        # The termination reason records how the call ended, but the backend's
        # independent topic analysis remains authoritative for completion.
        voice_intake_state["termination_reason"] = request.termination_reason
        if request.transcript_revision is not None:
            try:
                voice_intake_state["transcript_revision"] = int(
                    request.transcript_revision
                )
            except (TypeError, ValueError):
                pass
    # 4. Extract structured info via LLM
    voice_data_source = _voice_intake_turns_to_transcript(
        voice_intake_state.get("completed_turns") or []
    )
    stage_started = time.monotonic()
    voice_data = await _extract_voice_info(
        voice_data_source or transcript,
        request.candidate_id,
        timing_vapi_call_id,
        endpoint,
        request_id,
        _resume_roles_context(existing_candidate),
    )
    _voice_intake_timing(
        "extraction_finished",
        request_id=request_id,
        vapi_call_id=timing_vapi_call_id,
        transcript_revision=timing_revision,
        endpoint=endpoint,
        duration_ms=(time.monotonic() - stage_started) * 1000,
    )
    voice_data = _validate_voice_current_employment(
        voice_data, voice_data_source or transcript
    )
    correction = _detect_correction_updates(transcript, existing_candidate)
    correction_updates = dict(correction.get("updates") or {})
    if correction.get("remove", {}).get("current_company"):
        correction_updates["current_company"] = ""
    if correction_updates:
        voice_data = {**voice_data, "_correction_updates": correction_updates}

    # 5. Merge into existing profile, preferences, and resume state. Reload the
    # candidate first: narrative facts were saved above, and merging into the
    # snapshot read before that would overwrite them.
    stage_started = time.monotonic()
    existing_candidate = await _get_candidate_row(request.candidate_id)
    merged = await _persist_voice_intake_profile_state(
        request.candidate_id,
        existing_candidate,
        voice_data,
        voice_intake_state,
    )
    _voice_intake_timing(
        "profile_persisted",
        request_id=request_id,
        vapi_call_id=timing_vapi_call_id,
        transcript_revision=timing_revision,
        endpoint=endpoint,
        duration_ms=(time.monotonic() - stage_started) * 1000,
    )
    await _sync_voice_ledger(
        request.candidate_id, voice_intake_state, request.provider_event_id
    )
    await _sync_profile_updates_to_ledger(request.candidate_id, voice_data, "vapi")
    # Every saved call updates the profile writer and the meter, whether or
    # not the older topic tracker considers the intake complete. A call that
    # ends early still contains answers.
    if _deps().run_profile_ai:
        logger.info(
            "[voice-intake] profile_ai_trigger candidate_id=%s source=voice status=%s",
            request.candidate_id,
            voice_intake_state.get("status"),
        )
        await _deps().run_profile_ai(request.candidate_id)

    # 6. Mark intake as completed only when the actual intake questions have all been answered.
    async with SessionLocal() as db:
        await db.execute(
            text(
                "\n                UPDATE candidate_voice_intakes\n          "
                "      SET status = :status,\n                    completed_"
                "at = CASE WHEN :status = 'completed' THEN now() ELSE compl"
                "eted_at END\n                WHERE id = :id\n            "
            ),
            {"id": intake_id, "status": voice_intake_state["status"]},
        )
        await db.commit()

    logger.info("Voice intake saved status=%s", voice_intake_state["status"])
    _voice_intake_timing(
        "request_finished",
        request_id=request_id,
        vapi_call_id=timing_vapi_call_id,
        transcript_revision=timing_revision,
        endpoint=endpoint,
        duration_ms=(time.monotonic() - started) * 1000,
        intake_status=voice_intake_state["status"],
    )

    # Return updated profile so dashboard can refresh immediately
    updated_candidate = await _get_candidate_row(request.candidate_id)
    updated_profile_row = (
        dict(updated_candidate) if isinstance(updated_candidate, dict) else {}
    )
    updated_profile_row["candidate_certificates"] = await _load_candidate_certificates(
        request.candidate_id
    )
    updated_profile = _normalize_for_frontend(updated_profile_row)
    updated_profile["voice_intake_resume"] = voice_intake_state

    # The intake record is already committed above.  A sparse legacy profile
    # (or an unexpected empty merge result) must not turn that successful save
    # into a 500 while calculating this response-only metadata.
    candidate_for_comparison = candidate if isinstance(candidate, dict) else {}
    # A non-dict return represents no merge result, so report no field changes
    # rather than treating absent list keys as updates.
    merged_for_comparison = (
        merged if isinstance(merged, dict) else candidate_for_comparison
    )

    return {
        "status": voice_intake_state["status"],
        "intake_id": intake_id,
        "candidate_id": request.candidate_id,
        "fields_updated": [
            *[
                field
                for field in (
                    "summary",
                    "current_role",
                    "current_company",
                    "location",
                    "experience_years",
                    "skills",
                    "work_experience",
                    "education",
                )
                if merged_for_comparison.get(field)
                != candidate_for_comparison.get(field)
            ],
            *(
                ["projects"]
                if _parse_raw_data(merged_for_comparison.get("raw_data")).get(
                    "projects"
                )
                != _parse_raw_data(candidate_for_comparison.get("raw_data")).get(
                    "projects"
                )
                else []
            ),
        ],
        "profile": updated_profile,
        "voice_intake_state": voice_intake_state,
    }


async def candidate_voice_intake_progress(
    request: VoiceCandidateIntakeProgressRequest,
    authorization: str | None = Header(default=None),
    x_request_id: str | None = Header(default=None, alias="X-Request-ID"),
):
    async with _voice_intake_gate.hold(request.candidate_id):
        return await _candidate_voice_intake_progress(
            request, authorization=authorization, x_request_id=x_request_id
        )


async def _candidate_voice_intake_progress(
    request: VoiceCandidateIntakeProgressRequest,
    authorization: str | None = None,
    x_request_id: str | None = None,
):
    """Persist an in-progress voice intake snapshot without completing the profile merge."""
    request_id = _safe_voice_request_id(x_request_id)
    timing_vapi_call_id = _safe_voice_vapi_call_id(request.vapi_call_id)
    timing_revision = _safe_voice_transcript_revision(request.transcript_revision)
    endpoint = "/api/voice/candidate-intake/progress"
    started = time.monotonic()
    _voice_intake_timing(
        "request_started",
        request_id=request_id,
        vapi_call_id=timing_vapi_call_id,
        transcript_revision=timing_revision,
        endpoint=endpoint,
        source="browser",
    )
    transcript = (request.transcript or "").strip()
    _authorize_candidate(request.candidate_id, authorization)
    if not transcript and not request.voice_notes:
        raise HTTPException(status_code=400, detail="Transcript is empty.")
    candidate = await _get_candidate_row(request.candidate_id)
    voice_notes = _normalize_voice_notes(request.voice_notes, transcript)

    existing_raw = _parse_raw_data(candidate.get("raw_data"))
    existing_vi = _parse_raw_data(existing_raw.get("voice_intake"))
    try:
        incoming_revision = (
            int(request.transcript_revision)
            if request.transcript_revision is not None
            else None
        )
    except (TypeError, ValueError):
        incoming_revision = None
    try:
        stored_revision = (
            int(existing_vi.get("transcript_revision"))
            if existing_vi.get("transcript_revision") is not None
            else -1
        )
    except (TypeError, ValueError):
        stored_revision = -1
    stored_vapi_call_id = _clean_str(existing_vi.get("vapi_call_id"))
    incoming_vapi_call_id = _clean_str(request.vapi_call_id)
    same_vapi_call = bool(
        incoming_vapi_call_id
        and stored_vapi_call_id
        and incoming_vapi_call_id == stored_vapi_call_id
    )
    if (
        same_vapi_call
        and incoming_revision is not None
        and incoming_revision < stored_revision
    ):
        logger.warning("[voice-intake] ignored stale progress")
        _voice_intake_timing(
            "request_finished",
            request_id=request_id,
            vapi_call_id=timing_vapi_call_id,
            transcript_revision=timing_revision,
            endpoint=endpoint,
            duration_ms=(time.monotonic() - started) * 1000,
            outcome="stale",
        )
        return {
            "status": "ignored_stale",
            "accepted": False,
            "candidate_id": request.candidate_id,
            "transcript_revision": stored_revision,
            "voice_intake_resume": existing_vi,
        }
    completed_turns, pending_question = _voice_intake_turn_pairs(
        voice_notes, transcript
    )
    stage_started = time.monotonic()
    cached_analysis = _cached_voice_analysis(existing_vi, transcript)
    cached_voice_data = None
    if isinstance(cached_analysis, dict) and "llm_analysis" in cached_analysis:
        llm_analysis = cached_analysis.get("llm_analysis") or {}
        cached_voice_data = cached_analysis.get("voice_data")
    else:
        llm_analysis = cached_analysis
    if llm_analysis is not None:
        logger.info(
            "[voice-intake] analysis_cache_hit candidate=%s transcript_hash=%s",
            request.candidate_id, _voice_transcript_hash(transcript),
        )
    else:
        llm_analysis = await _llm_analyze_intake(
            candidate,
            completed_turns,
            pending_question,
            authoritative_next_question=(
                existing_vi.get("current_question")
                or existing_vi.get("next_question")
                or ""
            ),
            vapi_call_id=timing_vapi_call_id,
            endpoint=endpoint,
            request_id=request_id,
        )
    correction = _detect_correction_updates(transcript, candidate)
    correction_updates = dict(correction.get("updates") or {})
    if correction.get("remove", {}).get("current_company"):
        correction_updates["current_company"] = ""
    if correction_updates:
        llm_analysis = {**llm_analysis, "_correction_updates": correction_updates}
    try:
        await _persist_voice_narrative_facts(
            request.candidate_id,
            llm_analysis,
            completed_turns,
            session_id=None,
            source_message_id=request_id,
        )
    except Exception as fact_error:
        logger.warning("[voice-facts] persistence failed: %s", fact_error)
        if _is_explicit_correction_message(transcript):
            raise RuntimeError("correction fact persistence failed") from fact_error
    _voice_intake_timing(
        "analysis_finished",
        request_id=request_id,
        vapi_call_id=timing_vapi_call_id,
        transcript_revision=timing_revision,
        endpoint=endpoint,
        duration_ms=(time.monotonic() - stage_started) * 1000,
    )
    resume = _build_voice_intake_resume_from_notes(
        voice_notes,
        transcript,
        existing_vi,
        candidate_profile=candidate,
        llm_analysis=llm_analysis,
    )
    if not resume.get("status"):
        resume["status"] = "in_progress"
    if incoming_revision is not None:
        resume["transcript_revision"] = incoming_revision
    if incoming_vapi_call_id:
        resume["vapi_call_id"] = incoming_vapi_call_id
    if request.termination_reason:
        resume["termination_reason"] = request.termination_reason
    await _save_voice_intake_resume(request.candidate_id, resume)
    if resume.get("status") != "completed":
        # Mid-call snapshots only advance the conversation state. Extracting a
        # profile from a partial transcript every few seconds and merging each
        # copy rewrote the same story many times (descriptions grew with every
        # paraphrase, half-told roles became separate "Present" jobs, and every
        # tick bumped the matching revision). The profile is built once, from
        # the complete conversation, when the intake finishes.
        await _sync_voice_ledger(request.candidate_id, resume)
        logger.info(
            "[voice-intake] persisted progress status=%s; profile merge deferred",
            resume.get("status"),
        )
        _voice_intake_timing(
            "request_finished",
            request_id=request_id,
            vapi_call_id=timing_vapi_call_id,
            transcript_revision=timing_revision,
            endpoint=endpoint,
            duration_ms=(time.monotonic() - started) * 1000,
            intake_status=resume.get("status"),
        )
        return {
            "status": "saved",
            "accepted": True,
            "candidate_id": request.candidate_id,
            "transcript_revision": resume.get("transcript_revision"),
            "voice_intake_resume": resume,
        }
    voice_data_source = _voice_intake_turns_to_transcript(
        resume.get("completed_turns") or []
    )
    stage_started = time.monotonic()
    voice_data = (
        cached_voice_data
        if isinstance(cached_voice_data, dict)
        else await _extract_voice_info(
            voice_data_source or transcript,
            request.candidate_id,
            timing_vapi_call_id,
            endpoint,
            request_id,
            _resume_roles_context(candidate),
        )
        if (voice_data_source or transcript)
        else {}
    )
    _voice_intake_timing(
        "extraction_finished",
        request_id=request_id,
        vapi_call_id=timing_vapi_call_id,
        transcript_revision=timing_revision,
        endpoint=endpoint,
        duration_ms=(time.monotonic() - stage_started) * 1000,
    )
    voice_data = _validate_voice_current_employment(
        voice_data, voice_data_source or transcript
    )
    resume["analysis_cache"] = {
        "transcript_hash": _voice_transcript_hash(transcript),
        "result": {"llm_analysis": llm_analysis, "voice_data": voice_data},
    }
    await _save_voice_intake_resume(request.candidate_id, resume)
    stage_started = time.monotonic()
    await _persist_voice_intake_profile_state(
        request.candidate_id, candidate, voice_data, resume
    )
    _voice_intake_timing(
        "profile_persisted",
        request_id=request_id,
        vapi_call_id=timing_vapi_call_id,
        transcript_revision=timing_revision,
        endpoint=endpoint,
        duration_ms=(time.monotonic() - stage_started) * 1000,
    )
    await _sync_voice_ledger(request.candidate_id, resume)
    await _sync_profile_updates_to_ledger(request.candidate_id, voice_data, "vapi")
    if resume.get("status") == "completed" and _deps().run_profile_ai:
        logger.info("[voice-intake] profile_ai_trigger candidate_id=%s source=voice_progress status=completed", request.candidate_id)
        asyncio.create_task(_deps().run_profile_ai(request.candidate_id))
    resume_status = resume.get("status")
    if resume_status == "completed":
        logger.info(
            "[voice-intake] persisted progress status=%s; scheduling matching refresh",
            resume_status,
        )
    else:
        logger.info(
            "[voice-intake] persisted progress status=%s; matching refresh deferred",
            resume_status,
        )
    _voice_intake_timing(
        "request_finished",
        request_id=request_id,
        vapi_call_id=timing_vapi_call_id,
        transcript_revision=timing_revision,
        endpoint=endpoint,
        duration_ms=(time.monotonic() - started) * 1000,
        intake_status=resume_status,
    )
    return {
        "status": "saved",
        "accepted": True,
        "candidate_id": request.candidate_id,
        "transcript_revision": resume.get("transcript_revision"),
        "voice_intake_resume": resume,
    }



VAPI_SIGNATURE_HEADER = "x-signature"
VAPI_TIMESTAMP_HEADER = "x-timestamp"
# Vapi reuses the original timestamp when it retries with backoff, so the
# window must cover the whole retry plan, not only network delay.
VAPI_SIGNATURE_MAX_AGE_SECONDS = 30 * 60


def _vapi_hmac_valid(
    secret: str,
    body: bytes,
    signature: str,
    timestamp: str,
    *,
    now_ms: float | None = None,
) -> bool:
    """Verify a Vapi HMAC credential signature (sha256, hex).

    Vapi signs ``{timestamp}.{raw body}`` when it sends a timestamp header,
    otherwise the raw body. An optional ``sha256=`` prefix is accepted.
    """
    signature = signature.strip()
    if signature.lower().startswith("sha256="):
        signature = signature[len("sha256=") :]
    if not signature:
        return False
    timestamp = timestamp.strip()
    if timestamp:
        try:
            signed_at_ms = float(timestamp)
        except ValueError:
            return False
        current_ms = time.time() * 1000 if now_ms is None else now_ms
        if abs(current_ms - signed_at_ms) > VAPI_SIGNATURE_MAX_AGE_SECONDS * 1000:
            return False
        message = timestamp.encode("utf-8") + b"." + body
    else:
        message = body
    expected = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature.lower(), expected)


def _vapi_request_authenticated(
    request: StarletteRequest, secret: str, body: bytes
) -> bool:
    signature = request.headers.get(VAPI_SIGNATURE_HEADER, "")
    if signature:
        return _vapi_hmac_valid(
            secret, body, signature, request.headers.get(VAPI_TIMESTAMP_HEADER, "")
        )
    supplied = request.headers.get("x-vapi-secret", "")
    if not supplied:
        supplied = _get_bearer_token(request.headers.get("authorization"))
    return bool(supplied) and hmac.compare_digest(supplied, secret)


async def vapi_webhook(request: StarletteRequest):
    """Authenticate and idempotently process Vapi's authoritative terminal report.

    Accepts a Vapi HMAC credential signature, or the shared secret sent as
    ``x-vapi-secret`` or a Bearer token. All use ``VAPI_WEBHOOK_SECRET``.
    """
    webhook_secret = os.environ.get("VAPI_WEBHOOK_SECRET", "").strip()
    if not webhook_secret:
        raise HTTPException(status_code=503, detail="Vapi webhook is not configured.")
    body = await request.body()
    if not _vapi_request_authenticated(request, webhook_secret, body):
        raise HTTPException(status_code=401, detail="Invalid Vapi webhook signature.")
    try:
        payload = json.loads(body) if body else {}
    except (TypeError, ValueError):
        payload = {}

    if not isinstance(payload, dict):
        payload = {}
    message = payload.get("message")
    message_type = message.get("type") if isinstance(message, dict) else None
    event_type = payload.get("type") or message_type
    logger.info("Received authenticated VAPI webhook event: %s", event_type)

    # speech-update/conversation-update and other intermediate deliveries are
    # acknowledgements only.  VAPI's end-of-call-report is the terminal event.
    if event_type == "end-of-call-report":
        event = message if isinstance(message, dict) else payload
        call = event.get("call") if isinstance(event.get("call"), dict) else {}
        metadata = call.get("metadata") or event.get("metadata") or {}
        overrides = (
            call.get("assistantOverrides")
            if isinstance(call.get("assistantOverrides"), dict)
            else {}
        )
        variable_values = (
            overrides.get("variableValues")
            if isinstance(overrides.get("variableValues"), dict)
            else {}
        )
        candidate_id = metadata.get("candidateId") or metadata.get("candidate_id")
        candidate_id = (
            candidate_id
            or variable_values.get("candidateId")
            or variable_values.get("candidate_id")
        )
        artifact = (
            event.get("artifact") if isinstance(event.get("artifact"), dict) else {}
        )
        transcript = artifact.get("transcript") or event.get("transcript")
        call_id = str(call.get("id") or event.get("callId") or "").strip()
        transcript = transcript if isinstance(transcript, str) else ""
        transcript_hash = hashlib.sha256(transcript.encode()).hexdigest()
        provider_event_id = str(
            event.get("id")
            or payload.get("id")
            or f"vapi:{call_id or 'unknown'}:{event_type}:{transcript_hash}"
        )

        try:
            uuid.UUID(str(candidate_id))
        except (ValueError, AttributeError, TypeError):
            candidate_id = None

        if candidate_id and transcript.strip():
            claimed = await _claim_voice_provider_event(
                provider_event_id=provider_event_id,
                candidate_id=candidate_id,
                call_id=call_id,
                transcript=transcript,
                transcript_hash=transcript_hash,
                event_type=event_type,
            )
            if not claimed:
                return {"status": "duplicate", "provider_event_id": provider_event_id}
            outcome = await _process_voice_provider_event(
                provider_event_id, candidate_id, call_id, transcript
            )
            return {
                "status": "processed",
                "provider_event_id": provider_event_id,
                "intake_status": outcome.get("status"),
            }
    return {"status": "ok"}


VOICE_EVENT_MAX_ATTEMPTS = 5
VOICE_EVENT_STALE_MINUTES = 10


async def _claim_voice_provider_event(
    *,
    provider_event_id: str,
    candidate_id: str,
    call_id: str,
    transcript: str,
    transcript_hash: str,
    event_type: str,
) -> bool:
    """Claim a Vapi event for processing; True when this worker owns it.

    A new event is inserted. An event that previously failed, or that has
    been stuck in processing (the worker died), is claimed again so Vapi's
    own retry is processed instead of being answered as a duplicate. The
    transcript is kept on the event so the retry worker can reprocess it.
    """
    async with SessionLocal() as db:
        result = await db.execute(
            text("""
                INSERT INTO candidate_voice_provider_events
                    (provider_event_id, candidate_id, vapi_call_id, transcript_hash,
                     event_type, payload, status, attempt_count, updated_at)
                VALUES (:event_id, :candidate_id, NULLIF(:call_id, ''), :hash,
                        :event_type, CAST(:payload AS jsonb), 'processing', 1, now())
                ON CONFLICT (provider_event_id) DO UPDATE SET
                    status = 'processing',
                    attempt_count = candidate_voice_provider_events.attempt_count + 1,
                    payload = EXCLUDED.payload,
                    updated_at = now()
                WHERE candidate_voice_provider_events.status = 'failed'
                   OR (candidate_voice_provider_events.status = 'processing'
                       AND candidate_voice_provider_events.updated_at
                           < now() - (:stale_minutes * interval '1 minute'))
                RETURNING provider_event_id
            """),
            {
                "event_id": provider_event_id,
                "candidate_id": candidate_id,
                "call_id": call_id,
                "hash": transcript_hash,
                "event_type": event_type,
                "payload": json.dumps(
                    {"type": event_type, "call_id": call_id, "transcript": transcript}
                ),
                "stale_minutes": VOICE_EVENT_STALE_MINUTES,
            },
        )
        await db.commit()
    return result.fetchone() is not None


async def _process_voice_provider_event(
    provider_event_id: str, candidate_id: str, call_id: str, transcript: str
) -> dict[str, Any]:
    """Run voice intake for a claimed event and record the outcome on it."""
    try:
        outcome = await candidate_voice_intake(
            VoiceCandidateIntakeRequest(
                transcript=transcript,
                candidate_id=candidate_id,
                vapi_call_id=call_id or None,
                provider_event_id=provider_event_id,
            ),
            authorization=f"Bearer {_issue_candidate_session_token(candidate_id)}",
        )
    except Exception as error:
        async with SessionLocal() as db:
            await db.execute(
                text("""
                    UPDATE candidate_voice_provider_events
                    SET status = 'failed', last_error = :error, updated_at = now()
                    WHERE provider_event_id = :event_id
                """),
                {"event_id": provider_event_id, "error": type(error).__name__},
            )
            await db.commit()
        raise
    async with SessionLocal() as db:
        await db.execute(
            text("""
                UPDATE candidate_voice_provider_events
                SET status = 'processed', processed_at = now(), last_error = NULL,
                    updated_at = now()
                WHERE provider_event_id = :event_id
            """),
            {"event_id": provider_event_id},
        )
        await db.commit()
    return outcome if isinstance(outcome, dict) else {}


async def reprocess_failed_voice_events(limit: int = 10) -> int:
    """Retry failed or stuck end-of-call reports with backoff; returns attempts made."""
    async with SessionLocal() as db:
        result = await db.execute(
            text("""
                UPDATE candidate_voice_provider_events AS event
                SET status = 'processing', attempt_count = event.attempt_count + 1,
                    updated_at = now()
                WHERE event.provider_event_id IN (
                    SELECT provider_event_id FROM candidate_voice_provider_events
                    WHERE attempt_count < :max_attempts
                      AND payload ? 'transcript'
                      AND (
                        (status = 'failed'
                         AND updated_at < now() - (attempt_count * interval '1 minute'))
                        OR (status = 'processing'
                            AND updated_at < now() - (:stale_minutes * interval '1 minute'))
                      )
                    ORDER BY updated_at
                    LIMIT :limit
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING event.provider_event_id, event.candidate_id, event.vapi_call_id,
                          event.payload->>'transcript' AS transcript
            """),
            {
                "max_attempts": VOICE_EVENT_MAX_ATTEMPTS,
                "stale_minutes": VOICE_EVENT_STALE_MINUTES,
                "limit": limit,
            },
        )
        claimed = [dict(row) for row in result.mappings().fetchall()]
        await db.commit()
    for event in claimed:
        try:
            await _process_voice_provider_event(
                str(event["provider_event_id"]),
                str(event["candidate_id"]),
                str(event.get("vapi_call_id") or ""),
                str(event.get("transcript") or ""),
            )
        except Exception:
            logger.warning(
                "[vapi-webhook] reprocessing failed provider_event_id=%s",
                event["provider_event_id"],
            )
    return len(claimed)


VOICE_IMPLEMENTATIONS = {
    name: value
    for name, value in list(globals().items())
    if isinstance(value, FunctionType) and name != "configure_dependencies"
}

# Compatibility exports are composed by the application layer.

"""Matching v2: similarity-led qualification, rejection only for impossibilities.

v1 rejects a job for any missing listed skill or missing title-word evidence,
which left candidates with 0-1 recommendations.  v2 keeps only factual hard
gates (country, experience, work mode, known location, employment type,
technology and seniority clashes), requires a calibrated quality floor, and
turns skills/role/experience into ranking signals.

Mode is controlled by ``MATCHING_V2_MODE``:
  off     v1 only (default)
  shadow  v1 is persisted; v2 is computed and logged for comparison
  on      v2 is persisted
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import candidate_job_matching_service as v1
from location_matching import (
    country_eligible,
    job_location,
    location_preference_matches,
)
from skill_normalization import canonical_skill_key, skill_values

logger = logging.getLogger(__name__)

# Ranking weights (sum to 1.0).
W_SEMANTIC = 0.35
W_ROLE = 0.20
W_MUST_HAVE = 0.20
W_EXPERIENCE = 0.10
W_RESPONSIBILITY = 0.08
W_PREFERENCES = 0.07

MAX_PER_COMPANY_IN_TOP = 3
TOP_DIVERSITY_WINDOW = 10

# Titles that imply far more experience than most postings state.
_SENIORITY_MIN_YEARS = (
    (re.compile(r"\b(?:chief|cxo|cto|cfo|coo|ceo)\b"), 12.0),
    (re.compile(r"\b(?:vp|vice president)\b"), 10.0),
    (re.compile(r"\b(?:director|head of|head)\b"), 8.0),
    (re.compile(r"\bprincipal\b"), 7.0),
    (re.compile(r"\bstaff\b"), 6.0),
    (re.compile(r"\b(?:senior|sr)\b"), 3.0),
)


def mode() -> str:
    value = os.getenv("MATCHING_V2_MODE", "off").strip().lower()
    return value if value in {"off", "shadow", "on"} else "off"


def min_similarity() -> float:
    """Quality floor for semantic similarity; calibrate with the eval set."""
    try:
        return float(os.getenv("MATCHING_V2_MIN_SIMILARITY", "0.35"))
    except ValueError:
        return 0.35


def _technology_clash(target_roles: list[str], job_title: str) -> bool:
    """Target role names a technology; the job title names only other ones."""
    target_tech = {
        token
        for role in target_roles
        for token in v1._role_tokens(role)
        if token in v1._ROLE_TECHNOLOGY_TOKENS
    }
    if not target_tech:
        return False
    title_tech = v1._phrase_set(job_title) & v1._ROLE_TECHNOLOGY_TOKENS
    return bool(title_tech) and not (title_tech & target_tech)


def _seniority_clash(candidate_years: float | None, job_title: str) -> bool:
    if candidate_years is None:
        return False
    title = v1._normalize_text(job_title).casefold()
    for pattern, minimum in _SENIORITY_MIN_YEARS:
        if pattern.search(title):
            return (
                candidate_years
                + v1.EXPERIENCE_STRETCH_YEARS
                + v1.EXPERIENCE_EPSILON_YEARS
                < minimum
            )
    return False


def impossibility_reasons(
    signals: dict[str, Any], job: dict[str, Any], candidate_years: float | None
) -> list[str]:
    """Facts that make a job impossible; unknown job data never rejects."""
    reasons: list[str] = []
    candidate = signals.get("_candidate")
    if candidate is not None and not country_eligible(candidate, job):
        reasons.append("job_country_ineligible")
    work_mode = v1._job_work_mode(job)
    if v1._remote_only(signals.get("remote_preference")) and work_mode in {
        "onsite",
        "hybrid",
    }:
        reasons.append("workplace_preference_mismatch")
    locations = signals.get("preferred_locations") or []
    if (
        locations
        and work_mode != "remote"
        and signals.get("willing_to_relocate") is not True
    ):
        known = any(
            item.get("city") or item.get("state") or item.get("country_code")
            for item in job_location(job).get("locations") or []
        )
        # Only a known, different location is a conflict.
        if known and not location_preference_matches(locations, job):
            reasons.append("job_outside_explicit_locations")
    types = signals.get("employment_types") or []
    if (
        types
        and job.get("employment_type")
        and not any(
            v1._employment_type_key(preferred)
            == v1._employment_type_key(job.get("employment_type"))
            for preferred in types
        )
    ):
        reasons.append("employment_type_mismatch")
    job_text = v1._job_text(
        job.get("title", ""),
        job.get("description", ""),
        " ".join(
            str(value)
            for value in (
                job.get("requirements", ""),
                job.get("experience_required", ""),
                job.get("experience_level", ""),
            )
            if value
        ),
        job.get("skills"),
    )
    if not v1.experience_eligibility(
        candidate_years,
        job_text,
        job.get("experience_required"),
        signals.get("experience_reconciliation_status"),
    )["eligible"]:
        reasons.append("experience_outside_required_range")
    if signals.get("has_explicit_target_roles") and _technology_clash(
        signals.get("target_roles") or [], job.get("title") or ""
    ):
        reasons.append("technology_clash")
    if _seniority_clash(candidate_years, job.get("title") or ""):
        reasons.append("seniority_clash")
    return reasons


def must_have_coverage(
    candidate_skills: list[str], required_skills: list[str]
) -> float | None:
    """Share of must-have skills the candidate has; None when none are listed."""
    required_keys = {
        canonical_skill_key(value)
        for skill in required_skills
        for value in skill_values(skill)
        if canonical_skill_key(value)
    }
    if not required_keys:
        return None
    candidate_keys = {canonical_skill_key(skill) for skill in candidate_skills if skill}
    return len(required_keys & candidate_keys) / len(required_keys)


def score_job(
    *,
    signals: dict[str, Any],
    job: dict[str, Any],
    job_text: str,
    required_skills: list[str],
    semantic_score: float | None,
    role_semantic_score: float | None,
    responsibility_relevance: float | None,
    hybrid_components: dict[str, Any],
    candidate_years: float | None,
) -> tuple[bool, str | None, float, dict[str, Any]]:
    """Return (eligible, rejection_reason, score, components)."""
    reasons = impossibility_reasons(signals, job, candidate_years)
    if reasons:
        return False, reasons[0], 0.0, {}
    similarity = max(
        (float(s) for s in (semantic_score, role_semantic_score) if s is not None),
        default=0.0,
    )
    role_fit = float(hybrid_components.get("target_role_score") or 0.0)
    coverage = must_have_coverage(signals.get("skills") or [], required_skills)
    skill_hits = v1._count_skill_matches(signals.get("skills") or [], job_text)
    # Quality floor: semantically close or a clear role match, plus some
    # concrete role/skill evidence.  This is what keeps matches strict.
    close_enough = similarity >= min_similarity() or role_fit >= 0.5
    evidence = role_fit > 0.0 or skill_hits >= 2 or (coverage or 0.0) >= 0.5
    if not close_enough:
        return False, "below_similarity_floor", 0.0, {}
    if not evidence:
        return False, "no_role_or_skill_evidence", 0.0, {}
    skill_component = (
        coverage
        if coverage is not None
        else float(hybrid_components.get("skills_score") or 0.0)
    )
    score = (
        W_SEMANTIC * similarity
        + W_ROLE * role_fit
        + W_MUST_HAVE * skill_component
        + W_EXPERIENCE * float(hybrid_components.get("experience_fit_score") or 0.0)
        + W_RESPONSIBILITY * float(responsibility_relevance or 0.0)
        + W_PREFERENCES * float(hybrid_components.get("preference_score") or 0.0)
    )
    candidate_keys = {
        canonical_skill_key(skill) for skill in signals.get("skills") or [] if skill
    }
    components = {
        **hybrid_components,
        "matching_version": 2,
        "similarity": round(similarity, 4),
        "must_have_coverage": None if coverage is None else round(coverage, 4),
        "missing_required_skills": [
            skill
            for skill in required_skills
            if canonical_skill_key(skill) not in candidate_keys
        ],
        "final_score": round(score, 4),
        "why": _why(job, role_fit, coverage, required_skills, candidate_keys),
    }
    return True, None, score, components


def _why(
    job: dict[str, Any],
    role_fit: float,
    coverage: float | None,
    required_skills: list[str],
    candidate_keys: set[str],
) -> list[str]:
    reasons: list[str] = []
    if role_fit >= 0.5:
        reasons.append(f"Matches your target role: {job.get('title') or ''}".strip())
    shared = [s for s in required_skills if canonical_skill_key(s) in candidate_keys][
        :3
    ]
    if shared:
        reasons.append("You have " + ", ".join(shared))
    if coverage is not None and coverage < 1.0:
        reasons.append(f"Covers {round(coverage * 100)}% of must-have skills")
    return reasons


def diversify(
    scored: list[tuple[str, float, dict]], job_details: dict[str, dict]
) -> list[tuple[str, float, dict]]:
    """Cap any one company in the top window; overflow moves just below it."""
    top: list[tuple[str, float, dict]] = []
    overflow: list[tuple[str, float, dict]] = []
    per_company: dict[str, int] = {}
    for item in scored:
        if len(top) >= TOP_DIVERSITY_WINDOW:
            overflow.append(item)
            continue
        company = str(job_details.get(item[0], {}).get("company_name") or "").casefold()
        count = per_company.get(company, 0)
        if company and count >= MAX_PER_COMPANY_IN_TOP:
            overflow.append(item)
            continue
        per_company[company] = count + 1
        top.append(item)
    return top + overflow


def log_shadow_comparison(
    candidate_id: str,
    v1_ranked: list[tuple[str, float, dict]],
    v2_ranked: list[tuple[str, float, dict]],
    rejection_reasons: dict[str, int],
    job_details: dict[str, dict],
) -> None:
    v1_ids = [job_id for job_id, _, _ in v1_ranked]
    v2_ids = [job_id for job_id, _, _ in v2_ranked]
    logger.info(
        "[matching-v2-shadow] candidate=%s v1_count=%d v2_count=%d overlap=%d "
        "v2_rejections=%s v2_top=%s",
        candidate_id,
        len(v1_ids),
        len(v2_ids),
        len(set(v1_ids) & set(v2_ids)),
        dict(sorted(rejection_reasons.items())),
        [
            {
                "job_id": job_id,
                "title": job_details.get(job_id, {}).get("title"),
                "score": round(score, 4),
                "similarity": components.get("similarity"),
                "role": components.get("target_role_score"),
                "must_have": components.get("must_have_coverage"),
                "in_v1": job_id in v1_ids,
            }
            for job_id, score, components in v2_ranked[:50]
        ],
    )

"""Ingestion-time fallback for skills not exposed as ATS metadata."""

import asyncio
import json
import logging
import os
import re
from typing import Any

from app.job_ingestion.normalize import _html_text, _normalize_skill_values
# LEGACY GROQ IMPLEMENTATION - INACTIVE
# from groq_client import AllKeysRateLimitedError
from sarvam_client import AllKeysRateLimitedError
from skill_normalization import canonical_skill_key, merge_skills

logger = logging.getLogger(__name__)

_SYSTEM = (
    "Extract job metadata and return exactly one JSON object with these keys: "
    "skills (array of strings), experience_required (string or null), "
    "salary_range (string or null), employment_type (string or null). "
    "Extract only concise candidate-relevant skills or capabilities explicitly required or preferred. "
    "Include technologies, tools, methodologies, professional capabilities, and genuine soft skills. "
    "Never return company names, job titles, salary, location, benefits, employment type, years of "
    "experience, marketing language, business outcomes, or generic industry/domain labels. "
    "A product is valid only when a candidate can use it as a tool or platform. Return canonical names "
    "and avoid overlapping duplicates. Do not return sentences or duties."
)

_EXTRACTION_CONCURRENCY = max(
    1, int(os.getenv("JOB_SKILL_EXTRACTION_CONCURRENCY", "2"))
)
_EXTRACTION_SEMAPHORE = asyncio.Semaphore(_EXTRACTION_CONCURRENCY)
_FIELD_LIMITS = {
    "title": 500,
    "description": 12000,
    "requirements": 8000,
    "responsibilities": 8000,
}

_NON_SKILL_PATTERNS = (
    re.compile(r"^(?:remote|hybrid|on[- ]site)\s+(?:work|role|position)$", re.I),
    re.compile(r"^(?:esop|lta|salary|compensation|benefits?)$", re.I),
    re.compile(
        r"^(?:financial|healthcare|manufacturing|hospitality|education|infrastructure|energy)\s+(?:domain|sector|industry)$",
        re.I,
    ),
)
_DOMAIN_ONLY = {
    "healthcare",
    "manufacturing",
    "hospitality",
    "infrastructure",
    "education",
    "energy",
    "finance",
    "financial",
}
_DETERMINISTIC_ATS_PROVIDERS = {"greenhouse", "lever", "ashby"}


def _clean_extracted_skills(values: Any, job: dict[str, Any]) -> list[str]:
    """Conservatively remove metadata/title/company contamination from skills."""
    title = " ".join(str(job.get(key) or "") for key in ("title", "job_title"))
    company = " ".join(
        str(job.get(key) or "") for key in ("company_name", "company", "organization")
    )
    excluded = {canonical_skill_key(title), canonical_skill_key(company)} - {""}
    cleaned, seen = [], set()
    for value in _normalize_skill_values(values):
        text = " ".join(str(value).split()).strip(" .,:;-")
        if not text or canonical_skill_key(text) in excluded:
            continue
        if (
            any(pattern.fullmatch(text) for pattern in _NON_SKILL_PATTERNS)
            or text.casefold() in _DOMAIN_ONLY
        ):
            continue
        folded = re.sub(r"\s+", " ", text.casefold())
        if folded == "gis technology":
            text = "GIS"
        elif folded in {"bim modelling", "bim modeling"}:
            text = "BIM"
        elif folded == "revit mep":
            text = "Autodesk Revit MEP"
        key = canonical_skill_key(text)
        if key and key not in seen:
            seen.add(key)
            cleaned.append(text)
    return cleaned


def _bounded_text(value: Any, limit: int) -> str:
    text = _html_text(str(value or "")).strip()
    return text[:limit]


def _extraction_input(job: dict[str, Any]) -> dict[str, Any]:
    """Build a deterministic, bounded request without truncating JSON."""
    return {
        key: _bounded_text(job.get(key), limit) for key, limit in _FIELD_LIMITS.items()
    } | {
        "native_metadata": {
            key: job.get(key)
            for key in (
                "skills",
                "skills_required",
                "salary_range",
                "employment_type",
                "location",
            )
            if job.get(key) is not None
        }
    }


def _has_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def has_sufficient_deterministic_metadata(job: dict[str, Any]) -> bool:
    """Whether an ATS normalizer has already supplied every LLM target.

    These three providers expose enough structured data and job-description
    content for the normalizer to populate the semantic fields when they are
    present.  A description alone is not proof that its requirements were
    successfully parsed, so usable canonical skills and each scalar target
    are required before avoiding the semantic fallback.
    """
    if job.get("ats_type") not in _DETERMINISTIC_ATS_PROVIDERS:
        return False
    skills = _clean_extracted_skills(
        merge_skills(job.get("skills_required"), job.get("skills")), job
    )
    structured = job.get("structured_data")
    undisclosed = (
        structured.get("explicitly_undisclosed") if isinstance(structured, dict) else {}
    )
    if not isinstance(undisclosed, dict):
        undisclosed = {}

    def complete(field: str) -> bool:
        return _has_text(job.get(field)) or undisclosed.get(field) is True

    return (
        bool(skills)
        and complete("experience_required")
        and complete("salary_range")
        and _has_text(job.get("employment_type"))
    )


def has_sufficient_global_provider_metadata(job: dict[str, Any]) -> bool:
    """Whether Fantastic or TheirStack retained both usable provider skill arrays."""
    if job.get("ats_type") not in {"fantastic", "theirstack"}:
        return False
    return bool(_clean_extracted_skills(job.get("skills"), job)) and bool(
        _clean_extracted_skills(job.get("skills_required"), job)
    )


async def extract_missing_job_skills(job: dict[str, Any]) -> dict[str, Any]:
    """Monotonically enrich provider skills with optional semantic extraction."""
    original = _clean_extracted_skills(
        merge_skills(job.get("skills_required"), job.get("skills")), job
    )
    jd = _html_text(
        "\n".join(
            str(job.get(key) or "")
            for key in ("title", "description", "requirements", "responsibilities")
        )
    )
    if not jd.strip():
        return job
    # Provider metadata is already sufficient for this optional fallback. A
    # pending retry is the sole exception: it represents a prior unavailable
    # attempt and must be allowed to recover.
    status = (
        (job.get("structured_data") or {}).get("metadata_extraction_status")
        if isinstance(job.get("structured_data"), dict)
        else None
    )
    global_provider_metadata_is_sufficient = has_sufficient_global_provider_metadata(
        job
    )
    deterministic_ats_metadata_is_sufficient = has_sufficient_deterministic_metadata(
        job
    )
    if (
        # A completed record is normally safe to leave alone.  Fantastic and
        # TheirStack are the exception: their provider arrays are the
        # completeness signal, so a stale complete status cannot hide empty
        # or unusable canonical skills.
        (
            status == "complete"
            and job.get("ats_type") not in {"fantastic", "theirstack"}
        )
        or (
            # Historical rows used both values while awaiting a retry.  Neither
            # may be short-circuited by deterministic provider metadata.
            status not in {"pending", "pending_retry"}
            and (
                global_provider_metadata_is_sufficient
                or deterministic_ats_metadata_is_sufficient
            )
        )
        # Keep the established fallback behavior for every other provider.
        or (
            job.get("ats_type")
            not in {"fantastic", "theirstack", *_DETERMINISTIC_ATS_PROVIDERS}
            and job.get("skills")
            and not job.get("skills_required")
        )
    ):
        return job
    try:
        # LEGACY GROQ IMPLEMENTATION - INACTIVE
        # from groq_client import GroqClientPool
        # client = GroqClientPool()
        # model = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
        from sarvam_client import SarvamClient

        client = SarvamClient()
        model = os.environ.get("SARVAM_MODEL", "sarvam-105b")
        async with _EXTRACTION_SEMAPHORE:
            response = await client.chat.completions.create(
                model=model,
                temperature=0,
                response_format={"type": "json_object"},
                _telemetry={
                    "workflow": "job_skill_extraction",
                    "function_name": "extract_missing_job_skills",
                    "job_id": job.get("id") or job.get("job_id"),
                    "model": model,
                },
                messages=[
                    {"role": "system", "content": _SYSTEM},
                    {
                        "role": "user",
                        "content": json.dumps(_extraction_input(job), default=str),
                    },
                ],
            )
        payload = json.loads(response.choices[0].message.content or "{}")
        if not isinstance(payload, dict):
            raise ValueError("LLM returned non-object JSON")
        llm_skills = _clean_extracted_skills(payload.get("skills"), job)
        skills = merge_skills(original, llm_skills, canonical_display=True)
        if skills:
            job["skills_required"] = skills
            job["skills"] = skills
        exp = payload.get("experience_required")
        if isinstance(exp, str) and exp.strip():
            job["experience_required"] = exp.strip()
        elif exp is None and not job.get("experience_required"):
            job["experience_required"] = None
        if (
            not job.get("salary_range")
            and isinstance(payload.get("salary_range"), str)
            and payload["salary_range"].strip()
        ):
            job["salary_range"] = payload["salary_range"].strip()
        if (
            not job.get("employment_type")
            and isinstance(payload.get("employment_type"), str)
            and payload["employment_type"].strip()
        ):
            job["employment_type"] = payload["employment_type"].strip()
        if isinstance(job.get("structured_data"), dict):
            provenance: dict[str, list[str]] = {}
            for source_name, values in (("provider", original), ("llm", llm_skills)):
                for value in values:
                    key = canonical_skill_key(value)
                    if key:
                        provenance.setdefault(key, []).append(source_name)
            job["structured_data"]["llm_extraction"] = {
                "skills": llm_skills,
                "experience_required": job.get("experience_required"),
                "salary_range": job.get("salary_range"),
                "employment_type": job.get("employment_type"),
            }
            job["structured_data"]["skill_extraction"] = {
                "provider_skills": original,
                "llm_skills": llm_skills,
                "final_skills": skills,
                "provenance": provenance,
            }
            job["structured_data"]["metadata_extraction_status"] = "complete"
    except (AllKeysRateLimitedError, RuntimeError) as exc:
        # This is retryable, not an empty extraction. Keep every provider value
        # untouched so persistence cannot erase metadata while keys recover.
        if isinstance(job.get("structured_data"), dict):
            job["structured_data"]["metadata_extraction_status"] = "pending_retry"
        job["metadata_extraction_status"] = "pending_retry"
        logger.warning(
            "[job-skills] Sarvam unavailable for ats_job_id=%s; queued for retry: %s",
            job.get("ats_job_id"),
            exc,
        )
    except Exception as exc:
        logger.warning(
            "[job-skills] LLM extraction failed for ats_job_id=%s: %s",
            job.get("ats_job_id"),
            exc,
        )
        if original:
            job["skills_required"] = original
            job["skills"] = original
    return job

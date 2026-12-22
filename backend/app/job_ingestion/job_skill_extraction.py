"""Ingestion-time fallback for skills not exposed as ATS metadata."""

import asyncio
import json
import logging
import os
import re
from typing import Any

from app.job_ingestion.normalize import _html_text, validate_skill_values

# LEGACY GROQ IMPLEMENTATION - INACTIVE
# from groq_client import AllKeysRateLimitedError
from sarvam_client import AllKeysRateLimitedError, background_priority
from skill_normalization import canonical_skill_key, merge_skills

logger = logging.getLogger(__name__)

_SYSTEM = (
    "Extract only the requested job metadata and return exactly one JSON object. "
    "The requested keys will be listed in the user message. "
    "Supported keys are must_have_skills (array of strings), nice_to_have_skills "
    "(array of strings), experience_required (string or null), salary_range "
    "(string or null), and employment_type (string or null). "
    "must_have_skills: at most 8 hard skills the posting states a candidate MUST "
    "already have (technologies, tools, platforms, certifications, core domain "
    "methods), taken from required/must-have/minimum qualifications. Never put "
    "soft skills, personality traits, or anything marked preferred, plus, bonus, "
    "or nice to have in must_have_skills. When unsure, use nice_to_have_skills. "
    "nice_to_have_skills: other candidate-relevant skills the posting mentions, "
    "including preferred skills and genuine soft skills. "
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
# Bumped when skills_required started holding only must-have skills.  Rows
# without this marker may carry a padded required list from older runs.
SKILL_SPLIT_VERSION = 2
# Transient (never persisted) flag set by the backfill on stored rows whose
# required list may be padded and must be rebuilt from the model output.
SKILL_SPLIT_BACKFILL_FLAG = "_skill_split_backfill"
MAX_MUST_HAVE_SKILLS = 10
# Soft skills never gate eligibility, whatever the posting or model says.
_SOFT_SKILL_KEYS = {
    canonical_skill_key(value)
    for value in (
        "communication",
        "communication skills",
        "verbal communication",
        "written communication",
        "teamwork",
        "team player",
        "collaboration",
        "leadership",
        "problem solving",
        "problem-solving",
        "critical thinking",
        "time management",
        "attention to detail",
        "interpersonal skills",
        "adaptability",
        "creativity",
        "work ethic",
        "self-motivated",
        "multitasking",
        "organizational skills",
        "analytical skills",
        "stakeholder management",
        "customer service",
        "presentation skills",
        "negotiation",
        "decision making",
        "ownership",
        "fast learner",
    )
}


def _must_have_only(values: list[str]) -> list[str]:
    hard = [
        value for value in values if canonical_skill_key(value) not in _SOFT_SKILL_KEYS
    ]
    return hard[:MAX_MUST_HAVE_SKILLS]


def _mark_skill_split(job: dict[str, Any]) -> None:
    structured = job.get("structured_data")
    if isinstance(structured, dict):
        structured["skill_split_version"] = SKILL_SPLIT_VERSION


def _clean_extracted_skills(values: Any, job: dict[str, Any]) -> list[str]:
    """Conservatively remove metadata/title/company contamination from skills."""
    title = " ".join(str(job.get(key) or "") for key in ("title", "job_title"))
    company = " ".join(
        str(job.get(key) or "") for key in ("company_name", "company", "organization")
    )
    excluded = {canonical_skill_key(title), canonical_skill_key(company)} - {""}
    cleaned, seen = [], set()
    for value in validate_skill_values(
        values,
        excluded=(
            title,
            company,
            job.get("location"),
            job.get("city"),
            job.get("state"),
            job.get("country"),
        ),
    ):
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
    """Whether deterministic data satisfies the fields used by matching.

    Salary, employment type, and experience are optional enrichment fields;
    their absence is not a reason to send an otherwise usable posting to an
    LLM.  A usable skill set is the only mandatory semantic signal here.
    """
    if job.get("ats_type") not in _DETERMINISTIC_ATS_PROVIDERS:
        return False
    skills = _clean_extracted_skills(
        merge_skills(job.get("skills_required"), job.get("skills")), job
    )
    return bool(skills)


def has_sufficient_global_provider_metadata(job: dict[str, Any]) -> bool:
    """Whether a global-provider job has a completed skill split.

    Provider ``skills`` are general discovery metadata and do not prove that
    the description was analyzed for mandatory/preferred skills.  The
    persisted ``skill_extraction`` payload is written only after a successful
    extraction and deliberately records an empty ``must_have_skills`` list
    when no mandatory skills were found.
    """
    if job.get("ats_type") not in {"fantastic", "theirstack"}:
        return False
    structured = job.get("structured_data")
    if not isinstance(structured, dict):
        return False
    if structured.get("metadata_extraction_status") != "complete":
        return False
    extraction = structured.get("skill_extraction")
    return isinstance(extraction, dict) and isinstance(
        extraction.get("must_have_skills"), list
    )


def _requested_fields(job: dict[str, Any], original: list[str]) -> list[str]:
    """Return only fields that are genuinely missing and useful to enrich."""
    fields: list[str] = []
    if not original:
        fields.extend(("must_have_skills", "nice_to_have_skills"))
    # Experience is useful for scoring only when the provider did not expose
    # it and deterministic normalization could not find an explicit range.
    if not _has_text(job.get("experience_required")):
        fields.append("experience_required")
    return fields


async def extract_missing_job_skills(job: dict[str, Any]) -> dict[str, Any]:
    """Enrich provider skills, keeping must-have apart from nice-to-have.

    ``skills_required`` holds only must-have hard skills (a matching gate);
    ``skills`` holds every relevant skill (ranking and search only).
    """
    structured_in = job.get("structured_data")
    split_current = (
        isinstance(structured_in, dict)
        and structured_in.get("skill_split_version") == SKILL_SPLIT_VERSION
    )
    # A pre-split required list may be padded with preferred/soft skills, so
    # it is only trusted as must-have once it carries the current marker or
    # came from the provider/normalizer in this run.
    original_required = _must_have_only(
        _clean_extracted_skills(job.get("skills_required"), job)
    )
    original = _clean_extracted_skills(
        merge_skills(job.get("skills"), job.get("skills_required")), job
    )
    jd = _html_text(
        "\n".join(
            str(job.get(key) or "")
            for key in ("title", "description", "requirements", "responsibilities")
        )
    )
    if not jd.strip():
        return job
    requested_fields = _requested_fields(job, original)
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
            and split_current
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
        # Provider/normalizer required lists are explicit requirements; only
        # strip soft skills and cap them.  A pre-split stored list is left as
        # is here and re-extracted by the skill-split backfill instead.
        if split_current or status != "complete":
            if job.get("skills_required"):
                job["skills_required"] = original_required
            _mark_skill_split(job)
        return job
    try:
        # LEGACY GROQ IMPLEMENTATION - INACTIVE
        # from groq_client import GroqClientPool
        # client = GroqClientPool()
        # model = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
        from sarvam_client import SarvamClient

        client = SarvamClient()
        model = os.environ.get("SARVAM_MODEL", "sarvam-105b")
        # Job imports run in the background, behind people waiting on Eve.
        async with _EXTRACTION_SEMAPHORE:
            with background_priority():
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
                            "content": json.dumps(
                                {
                                    "requested_fields": requested_fields,
                                    **_extraction_input(job),
                                },
                                default=str,
                            ),
                        },
                    ],
                )
        payload = json.loads(response.choices[0].message.content or "{}")
        if not isinstance(payload, dict):
            raise ValueError("LLM returned non-object JSON")
        # A response without the split keys uses the pre-split "skills" key.
        split_response = "must_have_skills" in payload
        llm_must = _must_have_only(
            _clean_extracted_skills(
                payload.get("must_have_skills" if split_response else "skills"), job
            )
        )
        llm_nice = _clean_extracted_skills(payload.get("nice_to_have_skills"), job)
        llm_skills = merge_skills(llm_must, llm_nice)
        # Only a completed pre-split extraction can have padded the stored
        # list (the backfill re-runs exactly those rows); provider lists and
        # failed/pending attempts are explicit requirements and are kept.
        trust_original_required = split_current or (
            status != "complete" and not job.get(SKILL_SPLIT_BACKFILL_FLAG)
        )
        required = _must_have_only(
            merge_skills(
                original_required if trust_original_required else [],
                llm_must,
                canonical_display=True,
            )
        )
        skills = merge_skills(original, llm_must, llm_nice, canonical_display=True)
        job["skills_required"] = required
        if skills:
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
                "must_have_skills": required,
                "final_skills": skills,
                "provenance": provenance,
            }
            _mark_skill_split(job)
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
            job["skills_required"] = original_required
            job["skills"] = original
    return job

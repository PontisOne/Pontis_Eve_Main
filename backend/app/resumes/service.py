"""Resume extraction and processing services.

This module owns resume-specific processing while receiving application
infrastructure and domain callbacks explicitly from the composition layer.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.storage.documents import extract_pdf_text, extract_word_text
from fastapi import HTTPException
from sqlalchemy import text

logger = logging.getLogger(__name__)

RESUME_EMAIL_MISMATCH_ERROR = (
    "The email address on your resume does not match your login email. "
    "Please upload a resume with the matching email or sign in with the "
    "correct account."
)
RESUME_PHONE_MISMATCH_ERROR = (
    "The mobile number on your resume does not match the mobile number on "
    "your account. "
    "Please upload a resume with the matching number or update your account details."
)
# Stored as candidates.last_error; the onboarding page matches on
# "read any text" to show the candidate a file-specific message.
RESUME_UNREADABLE_ERROR = (
    "We couldn't read any text in this resume. Please upload a text-based PDF "
    "or Word file, not a scanned image."
)
RESUME_PROCESSING_FAILED_ERROR = (
    "We couldn't process that resume. Please check the file and try again."
)
# Sarvam pads JSON with a lot of whitespace, so a long resume can run past a
# small reply budget and arrive cut off (see WRITER_MAX_TOKENS in
# app/profile/eve_ai.py). Only generated tokens are billed. The second value
# is used once, when the first reply is not a readable JSON object.
RESUME_PARSE_MAX_TOKENS = (12000, 16000)
# Resume text sent to Sarvam for parsing. High enough that long resumes
# (10+ pages) are parsed whole instead of losing their later sections.
RESUME_PARSE_INPUT_CHARS = 100_000


def _normalized_email(value: Any) -> str:
    return str(value or "").strip().casefold()


def _normalized_phone(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _phones_match(left: Any, right: Any) -> bool:
    left_digits = _normalized_phone(left)
    right_digits = _normalized_phone(right)
    if not left_digits or not right_digits:
        return True
    comparable_digits = min(len(left_digits), len(right_digits), 10)
    return left_digits[-comparable_digits:] == right_digits[-comparable_digits:]


@dataclass(frozen=True)
class ResumeProcessingDependencies:
    session_local: Any
    profile_cache: Any
    openai_client: Any
    sarvam_model: str
    bad_request_error: type[Exception]
    openai_rate_limit_error: type[Exception]
    all_keys_rate_limited_error: type[Exception]
    sarvam_authentication_error: type[Exception]
    sarvam_error: type[Exception]
    sarvam_rate_limit_error: type[Exception]
    sarvam_timeout_error: type[Exception]
    sanitize_profile_mapping: Callable[[dict], dict]
    log_provider_exception: Callable[[Exception, str], None]
    upsert_candidate: Callable[..., Awaitable[Any]]
    trigger_matching: Callable[[str], Awaitable[Any]]
    detect_employment_gap: Callable[[dict], dict | None]
    parse_raw_data: Callable[[Any], dict]
    normalize_profile_key: Callable[[Any], str]
    extract_resume_text: Callable[[bytes, str], tuple[str, bool]]
    get_candidate_row: Callable[[str], Awaitable[dict]]
    read_upload_limited: Callable[..., Awaitable[bytes]]
    max_resume_bytes: int
    docs_dir: Path
    verify_candidate_session: Callable[[str, str], None]
    verify_google_registration: Callable[[str], tuple[str, str]]
    authorize_candidate: Callable[[str, str | None], None]
    get_bearer_token: Callable[[str | None], str]
    issue_candidate_session_token: Callable[[str], str]
    load_candidate_certificates: Callable[[str], Awaitable[list[dict]]]
    normalize_for_frontend: Callable[[dict], dict]
    resolve_candidate_document_path: Callable[[str, str, str | None], Path | None]
    seed_employment_gaps: Callable[[str, dict], Awaitable[None]] | None = None
    run_profile_ai: Callable[[str], Awaitable[Any]] | None = None


def extract_resume_text(
    file_bytes: bytes,
    extension: str,
    *,
    pdf_extractor: Callable[[bytes], tuple[str, bool]] = extract_pdf_text,
    word_extractor: Callable[[bytes, str], str] = extract_word_text,
) -> tuple[str, bool]:
    if extension == ".pdf":
        return pdf_extractor(file_bytes)
    try:
        return word_extractor(file_bytes, extension), False
    except Exception as exc:
        logger.warning("Word resume extraction failed: %s", type(exc).__name__)
        return "", False


def _resume_json_object(raw: Any) -> dict | None:
    """Return the JSON object in a Sarvam reply, or None if there is none.

    Sarvam can wrap the object in reasoning tags, a code fence or a few words
    even in JSON mode. This removes only that noise and never invents fields.
    """
    if not isinstance(raw, str):
        return None
    cleaned = re.sub(
        r"<think\b[^>]*>.*?</think>", "", raw, flags=re.IGNORECASE | re.DOTALL
    )
    cleaned = re.sub(r"<think\b[^>]*>.*$", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(cleaned[start : end + 1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


PARSE_SYSTEM = (
    "You are a resume parser. Extract structured data from the "
    "resume text and return ONLY valid JSON with these exact keys:\n{\n"
    '  "name": "",\n  "email": "",\n  "phone": "",\n  "headline": "",\n'
    '  "current_role": "",\n  "current_company": "",\n  "location": "",\n'
    '  "country": "",\n  "country_code": "",\n  "bio": "",\n'
    '  "experience_years": 0,\n  "skills": ["skill1"],\n'
    '  "work_experience": [{"title":"","company":"","start_date":"",'
    '"end_date":"","description":""}],\n  "projects": [{"title":"",'
    '"description":"","technologies":[]}],\n  "education": [{"degree":"",'
    '"institution":"","start_date":"","end_date":""}],\n'
    '  "certifications": ["cert1"]\n}\nExtract everything; never summarise or '
    "skip. work_experience lists every role in the resume, newest first, "
    "including the current one, freelance work and internships. Each role's "
    "description holds every bullet and line of that role word for word, one "
    "per line, including tools or skills lines. skills lists every skill, "
    "tool and technology named anywhere in the resume (skills sections, "
    "tools lines, project technologies). projects lists every named project, "
    "its description holding every bullet word for word.\n"
    "For education, extract the actual "
    'stated start and completion dates. Do not use "Present" for a completed '
    "degree; use it only when the resume explicitly says the course is current "
    "or ongoing. If only a completion year is stated, place it in end_date and "
    'leave start_date empty.\n"current_role" must be an actual job title '
    '(for example, "Python Developer"), never a skill, technology, database, '
    'company, or date range. "location" must be the candidate\'s actual '
    'geographic location or "Remote", never an education/employment date or '
    "timeline.\nFor projects, extract only explicitly described named projects "
    "or products. Keep the candidate's project title, their stated work, and "
    "explicitly named technologies. Do not turn a general job responsibility "
    "into a project and do not infer a title.\nReturn only the JSON object, "
    "no markdown, no explanation."
)


async def parse_resume_with_llm(
    resume_text: str,
    *,
    dependencies: ResumeProcessingDependencies,
    candidate_id: str | None = None,
    endpoint: str = "/api/onboarding/parse-resume",
    request_id: str | None = None,
) -> dict:
    telemetry = {
        "workflow": "resume_parsing",
        "function_name": "_parse_resume_with_llm",
        "candidate_id": candidate_id,
        "endpoint": endpoint,
        "request_id": request_id or str(uuid.uuid4()),
    }
    sent_text = resume_text[:RESUME_PARSE_INPUT_CHARS]
    logger.info(
        "[resume] sarvam_input chars=%d sent_chars=%d truncated=%s",
        len(resume_text),
        len(sent_text),
        len(sent_text) < len(resume_text),
    )
    request_kwargs = {
        "model": dependencies.sarvam_model,
        "messages": [
            {"role": "system", "content": PARSE_SYSTEM},
            {"role": "user", "content": sent_text},
        ],
        "temperature": 0,
        "max_tokens": RESUME_PARSE_MAX_TOKENS[0],
        "response_format": {"type": "json_object"},
        "_telemetry": telemetry,
    }
    malformed_error: Exception | None = None
    for attempt, max_tokens in enumerate(RESUME_PARSE_MAX_TOKENS, start=1):
        request_kwargs["max_tokens"] = max_tokens
        finish_reason = None
        started = time.monotonic()
        try:
            resp = await dependencies.openai_client.chat.completions.create(
                **request_kwargs
            )
            choice = resp.choices[0]
            finish_reason = getattr(choice, "finish_reason", None)
            raw = choice.message.content or "{}"
            logger.info(
                "[resume] sarvam_response attempt=%d duration_ms=%d status=%s chars=%d finish_reason=%s",
                attempt,
                int((time.monotonic() - started) * 1000),
                getattr(resp, "status_code", None),
                len(raw),
                finish_reason,
            )
        except dependencies.bad_request_error:
            request_kwargs.pop("response_format", None)
            telemetry["is_fallback"] = True
            try:
                resp = await dependencies.openai_client.chat.completions.create(
                    **request_kwargs
                )
                raw = resp.choices[0].message.content or "{}"
                parsed = _resume_json_object(raw)
                if parsed is None:
                    raise ValueError("resume parse fallback returned no JSON object")
                return dependencies.sanitize_profile_mapping(parsed)
            except Exception as retry_exc:
                dependencies.log_provider_exception(retry_exc, str(uuid.uuid4()))
                raise HTTPException(
                    status_code=502,
                    detail="Resume parsing provider rejected the request.",
                ) from retry_exc
        except (IndexError, AttributeError) as exc:
            logger.warning("[resume] sarvam_response_invalid attempt=%d error=%s", attempt, type(exc).__name__)
            malformed_error = exc
            raw = None
        except (
            dependencies.sarvam_rate_limit_error,
            dependencies.all_keys_rate_limited_error,
            dependencies.openai_rate_limit_error,
        ) as exc:
            logger.warning("[parse-resume] Sarvam rate limit exhausted")
            raise HTTPException(
                status_code=429,
                detail=(
                    "Resume parsing is temporarily unavailable due to high demand. "
                    "Please try again in a moment."
                ),
            ) from exc
        except dependencies.sarvam_authentication_error as exc:
            logger.warning("[parse-resume] Sarvam authentication failed")
            raise HTTPException(
                status_code=502, detail="Resume parsing provider authentication failed."
            ) from exc
        except dependencies.sarvam_timeout_error as exc:
            logger.warning("[parse-resume] Sarvam request timed out attempt=%d duration_ms=%d", attempt, int((time.monotonic() - started) * 1000))
            raise HTTPException(
                status_code=502,
                detail="Resume parsing provider timed out. Please retry.",
            ) from exc
        except dependencies.sarvam_error as exc:
            logger.warning(
                "[parse-resume] Sarvam provider failure: %s", type(exc).__name__
            )
            raise HTTPException(
                status_code=502,
                detail=(
                    "Resume parsing provider is temporarily unavailable. Please retry."
                ),
            ) from exc
        parsed = _resume_json_object(raw)
        if parsed is not None:
            return dependencies.sanitize_profile_mapping(parsed)
        if malformed_error is None:
            malformed_error = ValueError("resume parse returned no JSON object")
        # Size and finish reason only: the reply holds the candidate's resume data.
        logger.warning(
            "[parse-resume] malformed Sarvam response "
            "attempt=%d finish_reason=%s chars=%d",
            attempt,
            finish_reason,
            len(raw) if isinstance(raw, str) else 0,
        )
    raise HTTPException(
        status_code=502,
        detail="Resume parsing returned an invalid response. Please retry.",
    ) from malformed_error


# A resume still "pending" this long after processing started was left
# behind by a stopped server (a deploy or restart drops background work).
STUCK_PROCESSING_SECONDS = 8 * 60


async def recover_stuck_resume_processing(
    session_factory: Callable[[], Any],
    active_candidates: set[str],
    *,
    stuck_after_seconds: int = STUCK_PROCESSING_SECONDS,
) -> int:
    """Mark resumes left in processing as failed, so the candidate can retry.

    Without this, the onboarding button waits for "completed" forever. Only
    rows whose processing actually started are touched (sign-up rows are
    "pending" without ever starting), and never one this server is still
    processing.
    """
    async with session_factory() as db:
        result = await db.execute(
            text(
                "UPDATE candidates SET parsing_status = 'failed', "
                "last_error = :error, updated_at = now() "
                "WHERE parsing_status = 'pending' "
                "AND parsing_started_at IS NOT NULL "
                "AND parsing_started_at < now() - make_interval(secs => :stuck) "
                "AND NOT (id::text = ANY(:active)) "
                "RETURNING id"
            ),
            {
                "error": RESUME_PROCESSING_FAILED_ERROR,
                "stuck": stuck_after_seconds,
                "active": sorted(active_candidates),
            },
        )
        recovered = [str(row[0]) for row in result.fetchall()]
        await db.commit()
    for candidate_id in recovered:
        logger.warning(
            "[resume-background] stuck processing marked failed candidate_id=%s",
            candidate_id,
        )
    return len(recovered)


async def run_resume_parse_in_background(
    candidate_id: str,
    file_bytes: bytes,
    filename: str,
    *,
    dependencies: ResumeProcessingDependencies,
    active_candidates: set[str],
    parse_resume: Callable[..., Awaitable[dict]],
    application_context: dict[str, str] | None = None,
) -> None:
    if candidate_id in active_candidates:
        return
    active_candidates.add(candidate_id)
    started = time.monotonic()
    logger.info("[resume-background] started candidate_id=%s bytes=%d", candidate_id, len(file_bytes))
    try:
        extension = Path(filename).suffix.lower()
        # Text extraction (OCR for scanned PDFs, antiword for .doc) is slow
        # CPU work; a worker thread keeps the server answering everyone else.
        resume_text, _ = await asyncio.to_thread(
            dependencies.extract_resume_text, file_bytes, extension
        )
        if len(resume_text.strip()) < 50:
            logger.info(
                "[resume-background] unreadable resume candidate_id=%s", candidate_id
            )
            async with dependencies.session_local() as db:
                await db.execute(
                    text(
                        "UPDATE candidates SET parsing_status = 'failed', "
                        "last_error = :error, updated_at = now() WHERE id = :cid"
                    ),
                    {"cid": candidate_id, "error": RESUME_UNREADABLE_ERROR},
                )
                await db.commit()
            return
        parsed = await parse_resume(
            resume_text,
            candidate_id=candidate_id,
            endpoint="/api/onboarding/parse-resume/background",
        )
        async with dependencies.session_local() as db:
            identity = await db.execute(
                text("SELECT email, phone FROM candidates WHERE id = :cid LIMIT 1"),
                {"cid": candidate_id},
            )
            identity_row = identity.fetchone()
        login_email = identity_row[0] if identity_row else ""
        login_phone = identity_row[1] if identity_row else ""
        resume_email = parsed.get("email") if isinstance(parsed, dict) else ""
        if _normalized_email(login_email) and _normalized_email(resume_email):
            if _normalized_email(login_email) != _normalized_email(resume_email):
                async with dependencies.session_local() as db:
                    await db.execute(
                        text(
                            "UPDATE candidates SET parsing_status = 'failed', "
                            "last_error = :error, updated_at = now() WHERE id = :cid"
                        ),
                        {"cid": candidate_id, "error": RESUME_EMAIL_MISMATCH_ERROR},
                    )
                    await db.commit()
                logger.info(
                    "[resume-background] email mismatch candidate_id=%s", candidate_id
                )
                return
        resume_phone = parsed.get("phone") if isinstance(parsed, dict) else ""
        if (
            login_phone
            and resume_phone
            and not _phones_match(login_phone, resume_phone)
        ):
            async with dependencies.session_local() as db:
                await db.execute(
                    text(
                        "UPDATE candidates SET parsing_status = 'failed', "
                        "last_error = :error, updated_at = now() WHERE id = :cid"
                    ),
                    {"cid": candidate_id, "error": RESUME_PHONE_MISMATCH_ERROR},
                )
                await db.commit()
            logger.info(
                "[resume-background] phone mismatch candidate_id=%s", candidate_id
            )
            return
        await dependencies.upsert_candidate(
            parsed,
            hashlib.sha256(file_bytes).hexdigest(),
            file_bytes,
            filename,
            resume_text=resume_text,
            existing_id=candidate_id,
            application_context=application_context,
        )
        if dependencies.run_profile_ai:
            logger.info(
                "[resume-background] profile_ai_trigger candidate_id=%s source=resume",
                candidate_id,
            )
            asyncio.create_task(dependencies.run_profile_ai(candidate_id))
        logger.info("[resume-background] completed candidate_id=%s duration_ms=%d", candidate_id, int((time.monotonic() - started) * 1000))
        asyncio.ensure_future(dependencies.trigger_matching(candidate_id))
        if dependencies.seed_employment_gaps:
            asyncio.ensure_future(
                dependencies.seed_employment_gaps(candidate_id, parsed)
            )
    except Exception:
        logger.exception("[resume-background] failed candidate_id=%s duration_ms=%d", candidate_id, int((time.monotonic() - started) * 1000))
        async with dependencies.session_local() as db:
            await db.execute(
                text(
                    "UPDATE candidates SET parsing_status = 'failed', "
                    "last_error = :error, updated_at = now() WHERE id = :cid"
                ),
                {"cid": candidate_id, "error": RESUME_PROCESSING_FAILED_ERROR},
            )
            await db.commit()
    finally:
        active_candidates.discard(candidate_id)


async def seed_employment_gaps_after_parse(
    candidate_id: str,
    parsed: dict,
    *,
    dependencies: ResumeProcessingDependencies,
) -> None:
    profile_for_gap = {
        "experience": [
            {
                "title": w.get("title", ""),
                "company": w.get("company", ""),
                "start_date": w.get("start_date", ""),
                "end_date": w.get("end_date", ""),
            }
            for w in (parsed.get("work_experience") or [])
        ]
    }
    gap = dependencies.detect_employment_gap(profile_for_gap)
    if not gap:
        return
    try:
        async with dependencies.session_local() as db:
            row = await db.execute(
                text("SELECT raw_data FROM candidates WHERE id = :cid LIMIT 1"),
                {"cid": candidate_id},
            )
            result = row.fetchone()
        if not result:
            return
        raw_data = dependencies.parse_raw_data(result[0])
        voice_intake = dependencies.parse_raw_data(raw_data.get("voice_intake"))
        existing_gaps = voice_intake.get("employment_gaps") or []
        if any(
            dependencies.normalize_profile_key(g.get("gap_key"))
            == dependencies.normalize_profile_key(gap["gap_key"])
            for g in existing_gaps
            if isinstance(g, dict)
        ):
            return
        existing_gaps.append(
            {
                **{
                    key: gap[key]
                    for key in (
                        "gap_key",
                        "question",
                        "gap_days",
                        "previous_label",
                        "current_label",
                        "previous_end_label",
                        "current_start_label",
                    )
                },
                "status": "unanswered",
            }
        )
        voice_intake["employment_gaps"] = existing_gaps
        raw_data["voice_intake"] = voice_intake
        async with dependencies.session_local() as db:
            await db.execute(
                text(
                    "UPDATE candidates SET raw_data = CAST(:rd AS jsonb), "
                    "updated_at = now() WHERE id = :cid"
                ),
                {"rd": json.dumps(raw_data), "cid": candidate_id},
            )
            await db.commit()
        await dependencies.profile_cache.invalidate(candidate_id)
        logger.info("[gap-seed] seeded unanswered gap for candidate %s", candidate_id)
    except Exception as exc:
        logger.warning("[gap-seed] failed for candidate %s: %s", candidate_id, exc)

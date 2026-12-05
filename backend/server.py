import asyncio
import base64
import hashlib
import hmac
import html
import itertools
import json
import logging
import math
import os
import re
import secrets
import shutil
import time
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
import jwt as pyjwt
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Cookie,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    UploadFile,
)
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from jose import JWTError, jwt
from openai import BadRequestError
from openai import RateLimitError as OpenAIRateLimitError
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request as StarletteRequest

import profile_cache
from app.config import DATABASE_URL, ROOT_DIR
from app.db.infrastructure import SessionLocal, engine
from app.job_ingestion.lifecycle import candidate_visible_where
from app.providers.registry import SARVAM_MODEL, openai_client
from app.chat import service as _chat_service
from app.chat.router import router as chat_router
from app.voice import service as _voice_service
from app.voice.router import router as voice_router
from app.resumes.router import (
    ResumeRouteDependencies,
    configure_dependencies as configure_resume_route_dependencies,
    parse_resume as _resume_parse_resume,
    replace_resume as _resume_replace_resume,
    retry_resume_processing as _resume_retry_resume_processing,
    router as resume_router,
    verify_resume_identity as _resume_verify_resume_identity,
    delete_resume as _resume_delete_resume,
)
from app.resumes.service import (
    ResumeProcessingDependencies,
    extract_resume_text as _resume_extract_resume_text,
    parse_resume_with_llm as _resume_parse_with_llm,
    run_resume_parse_in_background as _resume_run_resume_parse_in_background,
    seed_employment_gaps_after_parse as _resume_seed_employment_gaps_after_parse,
)
from app.storage.paths import (
    ALLOWED_PROFILE_PHOTO_CONTENT_TYPES,
    DOCS_DIR,
    MAX_PROFILE_PHOTO_BYTES,
    candidate_photo_dir,
    candidate_storage_dir,
    delete_candidate_photo,
    document_media_type,
    photo_view_url,
    resolve_candidate_document_path,
    resolve_candidate_photo_path,
    restore_candidate_photo,
    validate_candidate_photo_upload,
)
from app.storage.documents import (
    CERTIFICATE_EXTENSIONS,
    extract_pdf_text as _extract_pdf_text,
    extract_word_text as _extract_word_text,
    read_upload_limited as _read_upload_limited,
    store_certificate_file,
    subprocess as subprocess,
)
from app.storage.router import (
    StorageRouteDependencies,
    configure_dependencies as configure_storage_route_dependencies,
    delete_profile_photo as _storage_delete_profile_photo,
    get_candidate_documents as _storage_get_candidate_documents,
    router as storage_router,
    upload_profile_photo as _storage_upload_profile_photo,
    view_application_resume as _storage_view_application_resume,
    view_profile_photo as _storage_view_profile_photo,
    view_resume as _storage_view_resume,
)
from app.pdf.profile import (
    _ats_clean_description,
    _build_candidate_profile_pdf,
    _build_candidate_profile_pdf_fallback,
    _candidate_profile_header,
    _candidate_profile_pdf_blocks,
    _candidate_profile_pdf_skill_groups,
    _candidate_profile_pdf_skills,
    _candidate_profile_social_links,
    _format_pdf_date,
    _format_pdf_date_range,
    _pdf_filename,
    _pdf_safe_text,
    _pdf_story_from_profile,
    _repair_known_pdf_mojibake,
    configure_dependencies as configure_pdf_dependencies,
)
from app.profile.persistence import (
    ProfilePersistenceDependencies,
    get_candidate_profile_payload as _profile_get_candidate_profile_payload,
    get_candidate_row as _profile_get_candidate_row,
    get_candidate_row_for_update as _profile_get_candidate_row_for_update,
    load_candidate_certificates as _profile_load_candidate_certificates,
)
from app.profile.projection import (
    ProfileProjectionDependencies,
    normalize_for_frontend as _profile_normalize_for_frontend,
)
from app.profile.router import (
    ManualProfileUpdateRequest,
    ProfileRouteDependencies,
    configure_dependencies as configure_profile_route_dependencies,
    router as profile_router,
)
from app.profile.service import (
    ProfileStrengthDependencies,
    ProfileUpdateDependencies,
    get_profile_strength as _profile_get_profile_strength,
    update_profile as _profile_update_profile,
)
from app.profile.workflows import (
    _apply_profile_updates as _profile_apply_profile_updates,
    _apply_profile_updates_in_transaction as _profile_apply_profile_updates_in_transaction,
    _merge_education as _profile_merge_education,
    _merge_resume_into_existing_profile as _profile_merge_resume_into_existing_profile,
    _merge_skills as _profile_merge_skills,
    _merge_voice_into_profile as _profile_merge_voice_into_profile,
    _merge_work_experience as _profile_merge_work_experience,
    _merge_projects as _profile_merge_projects,
    _normalize_projects as _profile_normalize_projects,
    _projects_explicitly_named_in_work_experience as _profile_projects_explicitly_named_in_work_experience,
    _normalize_certifications as _profile_normalize_certifications,
    _normalize_employment_types as _profile_normalize_employment_types,
    _normalize_preference_list as _profile_normalize_preference_list,
    _normalize_preferred_roles as _profile_normalize_preferred_roles,
    _normalize_skills as _profile_normalize_skills,
    _upsert_candidate as _profile_upsert_candidate,
    _upsert_candidate_preferences as _profile_upsert_candidate_preferences,
    configure_dependencies as _configure_profile_workflow_dependencies,
)
# LEGACY GROQ IMPLEMENTATION - INACTIVE
# from groq_client import AllKeysRateLimitedError, GroqClientPool
from sarvam_client import (
    AllKeysRateLimitedError,
    SarvamAuthenticationError,
    SarvamError,
    SarvamRateLimitError,
    SarvamTimeoutError,
)
from location_matching import country_code, country_eligible
from profile_extraction_schemas import ExtractionResult
from profile_extraction_service import extract_profile_field
from skill_normalization import canonical_skill_key
from vapi_config import vapi_configuration_status

try:
    import resend
except (
    ImportError
):  # pragma: no cover - exercised in environments without the SDK installed
    resend = None

LOCAL_TESTING_MODE = os.environ.get("LOCAL_TESTING_MODE", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
_retry_worker_task: asyncio.Task[None] | None = None


class _KeyedAsyncGate:
    """Serialize cancellable workflows independently for each candidate."""

    def __init__(self) -> None:
        self._entries: dict[str, dict[str, Any]] = {}

    @asynccontextmanager
    async def hold(self, key: str):
        entry = self._entries.get(key)
        if entry is None:
            entry = {"lock": asyncio.Lock(), "users": 0}
            self._entries[key] = entry
        entry["users"] += 1
        lock = entry["lock"]
        try:
            async with lock:
                yield
        finally:
            entry["users"] -= 1
            if entry["users"] == 0 and not lock.locked():
                self._entries.pop(key, None)


_voice_intake_gate = _KeyedAsyncGate()

MAX_RESUME_BYTES = 10 * 1024 * 1024
RESUME_REQUESTS_PER_WINDOW = 8
RESUME_RATE_WINDOW_SECONDS = 300
RESUME_PROCESSING_CONCURRENCY = 2
RESUME_PROCESSING_TIMEOUT_SECONDS = 180
_PRODUCTION_ENVIRONMENTS = {"production", "prod"}
_DEVELOPMENT_ENVIRONMENTS = {"development", "dev", "local"}
_INSECURE_CANDIDATE_SESSION_SECRETS = {
    "change-me",
    "changeme",
    "dev-candidate-session-secret",
    "password",
    "replace-me",
    "secret",
    "test",
    "your-secret-here",
}
CANDIDATE_SESSION_SECRET_MIN_LENGTH = 32
CANDIDATE_SESSION_SECRET = os.environ.get("CANDIDATE_SESSION_SECRET", "").strip()
CANDIDATE_SESSION_TTL_SECONDS = 60 * 60 * 24 * 30
GOOGLE_REGISTRATION_TTL_SECONDS = 10 * 60
SUPPORT_EMAIL_TO = "info@pontis.one"
LOCAL_DEV_AUTH_EMAILS_ENV = "LOCAL_DEV_AUTH_EMAILS"


def _runtime_environment() -> str:
    """Return the explicitly selected runtime environment.

    Local development remains opt-in to its own configured secret.  Production
    detection is intentionally based only on explicit environment markers; the
    repository does not infer Railway's deployment state.
    """
    return (
        (
            os.environ.get("EVE_ENVIRONMENT")
            or os.environ.get("ENVIRONMENT")
            or os.environ.get("RAILWAY_ENVIRONMENT")
            or "development"
        )
        .strip()
        .lower()
    )


def _local_dev_auth_emails() -> set[str]:
    """Return the explicitly configured local-development login emails."""
    raw = os.environ.get(LOCAL_DEV_AUTH_EMAILS_ENV, "")
    return {item.strip().casefold() for item in raw.split(",") if item.strip()}


def _validated_candidate_session_secret(
    secret: str | None = None, *, environment: str | None = None
) -> str:
    """Validate the dedicated candidate-session signing secret.

    This function never logs or includes the secret in an exception.  It is
    callable from startup tests and is also used by signing/verification so a
    misconfigured process cannot silently issue or accept sessions.
    """
    value = CANDIDATE_SESSION_SECRET if secret is None else secret
    value = (value or "").strip()
    runtime_environment = (environment or _runtime_environment()).strip().lower()
    normalized = value.lower()

    if not value:
        if runtime_environment in _PRODUCTION_ENVIRONMENTS:
            raise RuntimeError("CANDIDATE_SESSION_SECRET is required in production.")
        raise RuntimeError(
            "CANDIDATE_SESSION_SECRET must be configured for candidate sessions."
        )
    if normalized in _INSECURE_CANDIDATE_SESSION_SECRETS:
        raise RuntimeError("CANDIDATE_SESSION_SECRET is an insecure placeholder.")
    if len(value) < CANDIDATE_SESSION_SECRET_MIN_LENGTH:
        raise RuntimeError(
            "CANDIDATE_SESSION_SECRET does not meet the minimum strength requirement."
        )
    if value == os.environ.get("EVE_INTERNAL_TOKEN", "").strip():
        raise RuntimeError(
            "CANDIDATE_SESSION_SECRET must be separate from EVE_INTERNAL_TOKEN."
        )
    return value


_production_runtime = _runtime_environment() in _PRODUCTION_ENVIRONMENTS
app = FastAPI(
    docs_url=None if _production_runtime else "/docs",
    redoc_url=None if _production_runtime else "/redoc",
    openapi_url=None if _production_runtime else "/openapi.json",
)
api_router = APIRouter(prefix="/api")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def _configure_storage_route_dependencies() -> None:
    configure_storage_route_dependencies(
        StorageRouteDependencies(
            session_local=SessionLocal,
            profile_cache=profile_cache,
            docs_dir=DOCS_DIR,
            get_candidate_row=_get_candidate_row,
            authorize_candidate=_authorize_candidate,
            verify_candidate_session=_verify_candidate_session_token,
            get_bearer_token=_get_bearer_token,
            parse_raw_data=_parse_raw_data,
            resolve_application_resume_path=_resolve_application_resume_path,
        )
    )


def _safe_http_error_detail(status_code: int, detail: Any = None) -> str:
    """Return a client-safe message without exposing server diagnostics."""
    safe_by_status = {
        401: "Your session has expired. Please sign in again.",
        403: "You do not have permission to perform this action.",
        404: "The requested resource was not found.",
        408: "The request timed out. Please try again.",
        409: "This request conflicts with the current profile state.",
        413: "The uploaded content is too large.",
        429: "Too many requests. Please wait a moment and try again.",
        500: "Something went wrong on our server. Please try again later.",
        502: "The upstream service is unavailable. Please try again.",
        503: "The service is temporarily unavailable. Please try again later.",
        504: "The request is taking longer than expected. Please try again.",
    }
    if status_code in safe_by_status:
        return safe_by_status[status_code]
    if status_code < 400:
        return "The request could not be completed."
    if isinstance(detail, str):
        candidate = " ".join(detail.split()).strip()
        if (
            candidate
            and len(candidate) <= 200
            and not re.search(
                (
                    r"(?:password|secret|traceback|exception|sql|database|"
                    r"token|api[_ -]?key)"
                ),
                candidate,
                re.IGNORECASE,
            )
        ):
            return candidate
    return "The request could not be completed. Please try again."


def _configured_cors_origins() -> list[str]:
    """Return explicit browser origins without combining credentials with '*'."""
    raw = os.environ.get("CORS_ORIGINS") or os.environ.get("ALLOWED_ORIGINS") or ""
    origins = [
        origin.strip().rstrip("/") for origin in raw.split(",") if origin.strip()
    ]
    if not origins:
        # Safe local default. Production must set CORS_ORIGINS explicitly.
        origins = ["http://localhost:3000"]
    return list(dict.fromkeys(origins))


CORS_ORIGINS = _configured_cors_origins()
logger.info("Configured CORS origins: %s", CORS_ORIGINS)

_resume_rate_state: dict[str, list[float]] = {}
_resume_processing_semaphore = asyncio.Semaphore(RESUME_PROCESSING_CONCURRENCY)
_active_resume_background_candidates: set[str] = set()


def _resume_rate_limited(client_key: str) -> bool:
    now = asyncio.get_running_loop().time()
    recent = [
        timestamp
        for timestamp in _resume_rate_state.get(client_key, [])
        if now - timestamp < RESUME_RATE_WINDOW_SECONDS
    ]
    if len(recent) >= RESUME_REQUESTS_PER_WINDOW:
        _resume_rate_state[client_key] = recent
        return True
    recent.append(now)
    _resume_rate_state[client_key] = recent
    if len(_resume_rate_state) > 10000:
        _resume_rate_state.clear()
        _resume_rate_state[client_key] = [now]
    return False


def _llm_sdk_version() -> str:
    try:
        return package_version("openai")
    except PackageNotFoundError:
        return "unknown"


def _log_sarvam_chat_diagnostic(request_id: str, kwargs: dict[str, Any]) -> None:
    """Log non-sensitive metadata for the active candidate chat call.

    The event contains provider-neutral, non-sensitive request metadata.
    """
    logger.info(
        "LLM_CHAT_DIAGNOSTIC provider=sarvam request_id=%s model=%s has_tools=%s "
        "has_tool_choice=%s has_functions=%s has_function_call=%s "
        "has_response_format=%s sdk_version=%s",
        request_id,
        kwargs.get("model"),
        "tools" in kwargs,
        "tool_choice" in kwargs,
        "functions" in kwargs,
        "function_call" in kwargs,
        "response_format" in kwargs,
        _llm_sdk_version(),
    )


def _log_sarvam_chat_exception(exc: Exception, request_id: str) -> None:
    """Log sanitized Sarvam chat failures without exposing request content."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) or {}
    provider_request_id = getattr(exc, "request_id", None) or headers.get(
        "x-request-id"
    )
    logger.error(
        "LLM_CHAT_DIAGNOSTIC_ERROR provider=sarvam request_id=%s exception_type=%s "
        "status_code=%s error_code=%s error_type=%s provider_request_id=%s",
        request_id,
        type(exc).__name__,
        getattr(exc, "status_code", None) or getattr(response, "status_code", None),
        getattr(exc, "code", None),
        getattr(exc, "type", None),
        provider_request_id,
    )


@app.middleware("http")
async def reject_empty_voice_transcript_early(request: StarletteRequest, call_next):
    """Reject empty intake bodies before route dependencies or handler work."""
    if request.method == "POST" and request.url.path == "/api/voice/candidate-intake":
        body = await request.body()
        try:
            payload = json.loads(body or b"{}")
        except (TypeError, ValueError):
            payload = {}
        transcript = payload.get("transcript") if isinstance(payload, dict) else None
        if not isinstance(transcript, str) or not transcript.strip():
            return JSONResponse(
                status_code=400, content={"detail": "Transcript is empty."}
            )

        # Replay the body because Starlette request bodies are normally consumed once.
        async def replay_body():
            return {"type": "http.request", "body": body, "more_body": False}

        request = StarletteRequest(request.scope, receive=replay_body)
    return await call_next(request)


@app.middleware("http")
async def protect_resume_processing(request: StarletteRequest, call_next):
    resume_route = request.method == "POST" and (
        request.url.path == "/api/onboarding/parse-resume"
        or bool(
            re.match(
                r"^/api/candidate/[0-9a-fA-F-]{36}/resume/replace$", request.url.path
            )
        )
    )
    if resume_route and request.url.path == "/api/onboarding/parse-resume":
        client_key = request.client.host if request.client else "unknown"
        if _resume_rate_limited(client_key):
            return JSONResponse(
                status_code=429,
                content={
                    "detail": (
                        "Too many resume-processing requests. Please try again later."
                    )
                },
            )
    if not resume_route:
        return await call_next(request)
    try:
        await asyncio.wait_for(_resume_processing_semaphore.acquire(), timeout=1)
    except TimeoutError:
        return JSONResponse(
            status_code=503,
            content={"detail": "Resume processing is busy. Please retry shortly."},
        )
    try:
        return await asyncio.wait_for(
            call_next(request), timeout=RESUME_PROCESSING_TIMEOUT_SECONDS
        )
    except TimeoutError:
        return JSONResponse(
            status_code=504,
            content={"detail": "Resume processing timed out. Please retry."},
        )
    finally:
        _resume_processing_semaphore.release()


@app.middleware("http")
async def enforce_candidate_route_ownership(request: StarletteRequest, call_next):
    """Protect every /candidate/{id}/ resource, including newly added routes.

    Document/image view routes retain their existing form-token handling because
    browser navigation cannot attach an Authorization header.
    """
    match = re.match(r"^/api/candidate/([0-9a-fA-F-]{36})(?:/|$)", request.url.path)
    view_route = request.url.path.endswith("/view")
    if match and not view_route:
        try:
            _verify_candidate_session_token(
                _get_bearer_token(request.headers.get("authorization")), match.group(1)
            )
        except HTTPException as exc:
            return JSONResponse(
                status_code=exc.status_code, content={"detail": exc.detail}
            )
    return await call_next(request)


@app.middleware("http")
async def add_security_headers(request: StarletteRequest, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if _runtime_environment() in _PRODUCTION_ENVIRONMENTS:
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response


# ---------- Pydantic models ----------


class CandidateAuthPayload(BaseModel):
    candidate_id: str


class CandidateHelpRequest(BaseModel):
    candidate_id: str
    subject: str
    message: str


class JobSearchStatusRequest(BaseModel):
    status: Literal["happy_where_i_am", "actively_looking"]


class JobMatchImprovementRequest(BaseModel):
    """Edits to the uploaded resume's canonical representation."""

    profile_updates: dict[str, Any] = Field(default_factory=dict)
    fix_credit_claim_id: str | None = None
    confirmed_skills: list[str] = Field(default_factory=list)


class RazorpayVerificationRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


class CouponApplyRequest(BaseModel):
    coupon_code: str = ""
    plan_id: str = "candidate_3_month"


# ---------- Helpers ----------


_EXPERIENCE_OPEN_ENDED_MARKERS = {"present", "current", "ongoing", "now"}


def _normalize_experience_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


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

                parsed = parsed.replace(
                    day=_cal.monthrange(parsed.year, parsed.month)[1]
                )
            return int(parsed.timestamp())
        except ValueError:
            continue

    # Handle "Month YYYY" / "Mon YYYY" (e.g. "January 2025", "Jan 2025")
    for fmt in ("%B %Y", "%b %Y"):
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=UTC)
            if role == "end":
                import calendar as _cal

                last_day = _cal.monthrange(parsed.year, parsed.month)[1]
                parsed = parsed.replace(day=last_day)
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

    dates_text = _normalize_experience_text(
        item.get("dates") or item.get("duration") or ""
    )
    open_ended = _is_open_ended_experience_value(raw_end)
    if (
        not open_ended
        and has_explicit_end_field
        and not _normalize_experience_text(raw_end)
    ):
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

    def sort_key(
        entry: tuple[bool, int | None, int | None, int, dict],
    ) -> tuple[int, int, int, int]:
        open_ended, start, end, index, _item = entry
        # Display chronology is based on when the employment began. The end
        # date is only a fallback for legacy records without a start date.
        primary = start if start is not None else end
        secondary = end if end is not None else start
        return (
            0 if open_ended else 1,
            -(primary or 0),
            -(secondary or 0),
            index,
        )

    indexed.sort(key=sort_key)
    return [item for *_rest, item in indexed]


def _format_month_year_from_ts(value: int | None) -> str:
    if value is None:
        return ""
    return datetime.fromtimestamp(value, tz=UTC).strftime("%B %Y")


def _employment_gap_key(
    previous: dict, current: dict, previous_end: int | None, current_start: int | None
) -> str:
    parts = [
        _normalize_profile_key(
            previous.get("company") or previous.get("company_name") or ""
        ),
        _normalize_profile_key(previous.get("title") or previous.get("role") or ""),
        str(previous_end or ""),
        _normalize_profile_key(
            current.get("company") or current.get("company_name") or ""
        ),
        _normalize_profile_key(current.get("title") or current.get("role") or ""),
        str(current_start or ""),
    ]
    return "|".join(parts)


def _describe_experience_item(exp: dict) -> str:
    title = _normalize_profile_text(exp.get("title") or exp.get("role") or "")
    company = _normalize_profile_text(
        exp.get("company") or exp.get("company_name") or ""
    )
    if title and company:
        return f"{title} at {company}"
    return title or company or "your previous role"


def _detect_employment_gap(profile: dict) -> dict | None:
    experience = profile.get("experience") or profile.get("work_experience") or []
    if not isinstance(experience, list) or len(experience) < 2:
        return None

    unique: list[dict] = []
    seen: set[str] = set()
    for item in _sort_experience_for_display(experience):
        if not isinstance(item, dict):
            continue
        key = _normalize_profile_key(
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
            {
                "item": item,
                "index": index,
                "open_ended": open_ended,
                "start": start,
                "end": end,
            }
        )

    if len(periods) < 2:
        return None

    periods.sort(key=lambda p: (p["start"] or 0, p["end"] or p["start"] or 0))

    raw_data = profile.get("raw_data") or {}
    if isinstance(raw_data, str):
        try:
            raw_data = json.loads(raw_data)
        except Exception:
            raw_data = {}
    voice_intake = _parse_raw_data(raw_data.get("voice_intake"))
    explained = {
        _normalize_profile_key(entry.get("gap_key"))
        for entry in (voice_intake.get("employment_gaps") or [])
        if isinstance(entry, dict) and _clean_str(entry.get("answer"))
    }

    candidates: list[dict] = []
    for prev, curr in itertools.pairwise(periods):
        prev_end = prev["end"]
        curr_start = curr["start"]
        if prev["open_ended"] or prev_end is None or curr_start is None:
            continue
        if curr_start <= prev_end:
            continue

        gap_days = max(0, int((curr_start - prev_end) / 86400) - 1)
        if gap_days < 30:
            continue

        previous_item = prev["item"]
        current_item = curr["item"]
        gap_key = _employment_gap_key(previous_item, current_item, prev_end, curr_start)
        if _normalize_profile_key(gap_key) in explained:
            continue

        candidates.append(
            {
                "gap_key": gap_key,
                "gap_days": gap_days,
                "previous": previous_item,
                "current": current_item,
                "previous_end": prev_end,
                "current_start": curr_start,
            }
        )

    if not candidates:
        return None

    gap = candidates[-1]
    previous_item = gap["previous"]
    current_item = gap["current"]
    previous_end_label = _format_month_year_from_ts(gap["previous_end"])
    current_start_label = _format_month_year_from_ts(gap["current_start"])
    return {
        "gap_key": gap["gap_key"],
        "gap_days": gap["gap_days"],
        "previous_label": _describe_experience_item(previous_item),
        "current_label": _describe_experience_item(current_item),
        "previous_end_label": previous_end_label,
        "current_start_label": current_start_label,
        "question": (
            f"I noticed a gap between {_describe_experience_item(previous_item)}"
            f" ending in {previous_end_label} and "
            f"{_describe_experience_item(current_item)}"
            f" starting in {current_start_label}. What should I note for that period?"
        ),
    }


def _employment_gap_answered(profile: dict) -> dict | None:
    gap = _detect_employment_gap(profile)
    if gap:
        return None
    raw_data = profile.get("raw_data") or {}
    if isinstance(raw_data, str):
        try:
            raw_data = json.loads(raw_data)
        except Exception:
            raw_data = {}
    voice_intake = _parse_raw_data(raw_data.get("voice_intake"))
    records = voice_intake.get("employment_gaps") or []
    for entry in reversed(records):
        if not isinstance(entry, dict):
            continue
        answer = _clean_str(entry.get("answer"))
        if not answer:
            continue
        return {
            "gap_key": _clean_str(entry.get("gap_key")),
            "question": _clean_str(entry.get("question")),
            "answer": answer,
        }
    return None




def _build_career_gap_vapi_vars(profile: dict) -> dict:
    """
    Derive career-gap VAPI variables from the candidate profile.
    Returns the four variables expected by the VAPI assistant:
      career_gap_detected, career_gap_start, career_gap_end, career_gap_context
    """
    gap = _detect_employment_gap(profile)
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


def _truncate_date_to_month(value) -> str:
    """Return YYYY-MM from a YYYY-MM-DD string; pass other values through."""
    text = str(value).strip() if value is not None else ""
    m = re.match(r"^(\d{4}-\d{2})-\d{2}$", text)
    return m.group(1) if m else text


def _normalize_for_frontend(c: dict) -> dict:
    return _profile_normalize_for_frontend(c, _profile_projection_dependencies())


def _profile_projection_dependencies() -> ProfileProjectionDependencies:
    from profile_strength_service import calculate_profile_strength_v2

    return ProfileProjectionDependencies(
        sort_experience=_sort_experience_for_display,
        truncate_date_to_month=_truncate_date_to_month,
        is_open_ended_experience_value=_is_open_ended_experience_value,
        normalize_experience_text=_normalize_experience_text,
        build_voice_intake_resume=_build_voice_intake_resume,
        calculate_profile_strength=calculate_profile_strength_v2,
        apply_strength_override=_apply_profile_strength_test_override,
        normalize_certifications=_normalize_certifications,
        normalize_skills=_normalize_skills,
        normalize_projects=_normalize_projects,
        normalize_availability=_normalize_availability_value,
        classify_preferences=_classify_role_and_employment_preferences,
        public_opportunity_type=_public_opportunity_type,
        candidate_photo_url=_candidate_photo_url,
        build_career_gap_vapi_vars=_build_career_gap_vapi_vars,
    )


async def _get_candidate_profile_payload(candidate_id: str) -> dict:
    return await _profile_get_candidate_profile_payload(
        candidate_id, _profile_persistence_dependencies()
    )


async def _load_candidate_certificates(candidate_id: str) -> list[dict]:
    return await _profile_load_candidate_certificates(
        candidate_id, _profile_persistence_dependencies()
    )


def _profile_persistence_dependencies() -> ProfilePersistenceDependencies:
    return ProfilePersistenceDependencies(
        session_local=SessionLocal,
        profile_cache=profile_cache,
        parse_raw_data=_parse_raw_data,
        normalize_frontend=_normalize_for_frontend,
        build_missing_questions=_build_authoritative_missing_questions,
        http_exception=HTTPException,
        get_candidate_row_callback=_get_candidate_row,
        load_certificates_callback=_load_candidate_certificates,
    )


def _profile_update_dependencies() -> ProfileUpdateDependencies:
    return ProfileUpdateDependencies(
        persistence=_profile_persistence_dependencies(),
        increment_matching_profile_revision=_increment_matching_profile_revision,
        profile_update_transaction=_profile_update_transaction,
        trigger_matching=_trigger_matching,
        get_profile_payload=_get_candidate_profile_payload,
    )


def _profile_strength_dependencies() -> ProfileStrengthDependencies:
    from profile_strength_service import calculate_profile_strength_v2

    return ProfileStrengthDependencies(
        persistence=_profile_persistence_dependencies(),
        calculate_profile_strength=calculate_profile_strength_v2,
        apply_test_override=_apply_profile_strength_test_override,
    )


def _profile_route_dependencies() -> ProfileRouteDependencies:
    return ProfileRouteDependencies(
        persistence=_profile_persistence_dependencies(),
        update=_profile_update_dependencies(),
        strength=_profile_strength_dependencies(),
        authorize_candidate=_authorize_candidate,
        pdf_safe_text=_pdf_safe_text,
        pdf_filename=_pdf_filename,
        build_candidate_profile_pdf=_build_candidate_profile_pdf,
    )


def _parse_raw_data(raw_data: Any) -> dict:
    if isinstance(raw_data, dict):
        return dict(raw_data)
    if isinstance(raw_data, str):
        try:
            parsed = json.loads(raw_data)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _candidate_storage_dir(candidate_id: str) -> Path:
    return candidate_storage_dir(DOCS_DIR, candidate_id)


def _resolve_candidate_document_path(
    candidate_id: str, document_type: str, stored_reference: Any
) -> Path | None:
    return resolve_candidate_document_path(
        DOCS_DIR, candidate_id, document_type, stored_reference
    )


def _document_media_type(path: Path) -> str:
    return document_media_type(path)


def _issue_candidate_session_token(candidate_id: str) -> str:
    signing_secret = _validated_candidate_session_secret()
    now = int(datetime.now(UTC).timestamp())
    payload = {
        "sub": candidate_id,
        "iat": now,
        "exp": now + CANDIDATE_SESSION_TTL_SECONDS,
        "scope": "candidate",
    }
    return jwt.encode(payload, signing_secret, algorithm="HS256")


def _issue_google_registration_token(subject: str, email: str) -> str:
    """Bind an unmapped Google identity to one short-lived onboarding attempt."""
    signing_secret = _validated_candidate_session_secret()
    now = int(datetime.now(UTC).timestamp())
    payload = {
        "sub": subject,
        "email": email,
        "scope": "google_registration",
        "iat": now,
        "exp": now + GOOGLE_REGISTRATION_TTL_SECONDS,
        "jti": str(uuid.uuid4()),
    }
    return pyjwt.encode(payload, signing_secret, algorithm="HS256")


def _verify_google_registration_token(token: str) -> tuple[str, str]:
    if not token:
        raise HTTPException(status_code=401, detail="Google registration is required.")
    try:
        payload = pyjwt.decode(
            token,
            _validated_candidate_session_secret(),
            algorithms=["HS256"],
            options={"require": ["sub", "email", "scope", "iat", "exp", "jti"]},
        )
    except pyjwt.PyJWTError as exc:
        raise HTTPException(
            status_code=401, detail="Invalid or expired Google registration."
        ) from exc
    subject = payload.get("sub")
    email = payload.get("email")
    if (
        payload.get("scope") != "google_registration"
        or not isinstance(subject, str)
        or not subject.strip()
        or not isinstance(email, str)
        or not email.strip()
    ):
        raise HTTPException(
            status_code=401, detail="Invalid or expired Google registration."
        )
    return subject.strip(), email.strip()


async def _create_google_identity_or_resolve_winner(
    db: Any,
    *,
    candidate_id: str,
    subject: str,
    verified_email: str,
) -> tuple[str, bool]:
    """Insert one Google mapping or return a verified concurrent winner."""
    try:
        identity_result = await db.execute(
            text("""
            INSERT INTO oauth_identities
                (id, provider, provider_subject, candidate_id)
            VALUES
                (:id, 'google', :subject, :candidate_id)
            ON CONFLICT (provider, provider_subject) DO NOTHING
            RETURNING candidate_id
        """),
            {
                "id": str(uuid.uuid4()),
                "subject": subject,
                "candidate_id": candidate_id,
            },
        )
    except IntegrityError as exc:
        await db.rollback()
        logger.error(
            "Google identity creation failed category=schema_or_identity_conflict"
        )
        raise HTTPException(
            status_code=503,
            detail="Google registration is temporarily unavailable.",
        ) from exc

    if identity_result.fetchone():
        return candidate_id, True

    await db.rollback()
    winner_result = await db.execute(
        text("""
        SELECT oi.candidate_id, c.email
        FROM oauth_identities oi
        JOIN candidates c ON c.id = oi.candidate_id
        WHERE oi.provider = 'google'
          AND oi.provider_subject = :subject
        LIMIT 1
    """),
        {"subject": subject},
    )
    winner = winner_result.fetchone()
    if (
        not winner
        or not isinstance(winner[1], str)
        or winner[1].strip().casefold() != verified_email.strip().casefold()
    ):
        raise HTTPException(
            status_code=409,
            detail="This Google identity cannot be linked automatically.",
        )
    return str(winner[0]), False


def _verify_candidate_session_token(token: str, candidate_id: str) -> None:
    if not token:
        raise HTTPException(status_code=401, detail="Missing candidate session.")
    signing_secret = _validated_candidate_session_secret()
    try:
        payload = jwt.decode(token, signing_secret, algorithms=["HS256"])
    except JWTError:
        raise HTTPException(
            status_code=401, detail="Invalid candidate session."
        ) from None
    if payload.get("scope") != "candidate" or payload.get("sub") != candidate_id:
        raise HTTPException(status_code=403, detail="Forbidden.")


def _authenticated_candidate_id(authorization: str | None) -> str:
    """Return the candidate subject from a validated bearer session."""
    token = _get_bearer_token(authorization)
    if not token:
        raise HTTPException(status_code=401, detail="Missing candidate session.")
    signing_secret = _validated_candidate_session_secret()
    try:
        payload = jwt.decode(token, signing_secret, algorithms=["HS256"])
    except JWTError:
        raise HTTPException(
            status_code=401, detail="Invalid candidate session."
        ) from None
    candidate_id = payload.get("sub")
    if payload.get("scope") != "candidate" or not isinstance(candidate_id, str):
        raise HTTPException(status_code=403, detail="Forbidden.")
    return candidate_id


def _get_bearer_token(authorization: str | None) -> str:
    if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
        return ""
    return authorization[7:].strip()


def _authorize_candidate(candidate_id: str, authorization: str | None) -> None:
    """Enforce ownership for every browser-facing candidate-scoped operation."""
    _verify_candidate_session_token(_get_bearer_token(authorization), candidate_id)


def _verify_document_view_session(
    candidate_id: str, authorization: str | None, candidate_token: str | None
) -> None:
    """Authorize a file GET or a targeted browser form POST.

    Browser navigations cannot carry an Authorization header. The form POST
    keeps the session token out of the URL and lets the browser render the
    original FileResponse, rather than a JavaScript Blob.
    """
    _verify_candidate_session_token(
        _get_bearer_token(authorization) or (candidate_token or ""), candidate_id
    )


def _build_support_email_text(message: str) -> str:
    return message.strip()


async def _send_support_email(
    subject: str,
    message: str,
    candidate_email: str = "",
) -> None:
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    from_email = os.environ.get("RESEND_FROM_EMAIL", "").strip()
    if not api_key or not from_email:
        raise HTTPException(status_code=503, detail="Support email is not configured.")
    if resend is None or not hasattr(resend, "Emails"):
        raise HTTPException(status_code=503, detail="Support email is unavailable.")

    params: dict[str, Any] = {
        "from": from_email,
        "to": [SUPPORT_EMAIL_TO],
        "subject": subject.strip(),
        "text": _build_support_email_text(message=message),
    }
    if candidate_email.strip():
        params["reply_to"] = candidate_email.strip()

    def _deliver() -> Any:
        resend.api_key = api_key
        return resend.Emails.send(params)

    try:
        await asyncio.to_thread(_deliver)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to send candidate help email via Resend: %s", exc)
        raise HTTPException(
            status_code=502, detail="Failed to send support email."
        ) from exc


def _candidate_photo_dir(candidate_id: str) -> Path:
    return candidate_photo_dir(DOCS_DIR, candidate_id)


def _photo_view_url(candidate_id: str, cache_key: str | None = None) -> str:
    return photo_view_url(candidate_id, cache_key)


def _resolve_candidate_photo_path(candidate_id: str, file_path: Any) -> Path | None:
    return resolve_candidate_photo_path(DOCS_DIR, candidate_id, file_path)


async def _delete_candidate_photo(candidate_id: str, file_path: Any = None) -> None:
    await delete_candidate_photo(DOCS_DIR, candidate_id, file_path)


def _validate_candidate_photo_upload(content_type: str, file_bytes: bytes) -> str:
    return validate_candidate_photo_upload(content_type, file_bytes)


def _candidate_photo_url(candidate: dict, raw_data: dict) -> str | None:
    candidate_id = str(candidate.get("id") or candidate.get("candidate_id") or "")
    if not candidate_id:
        stored_url = candidate.get("photo_url")
        return _clean_str(stored_url) or None

    stored_url = raw_data.get("photo_url")
    if _clean_str(stored_url):
        return stored_url

    profile_url = candidate.get("photo_url")
    if _clean_str(profile_url):
        return profile_url

    stored_path = raw_data.get("photo_file_path")
    if _resolve_candidate_photo_path(candidate_id, stored_path):
        return _photo_view_url(candidate_id, raw_data.get("photo_version"))

    return None


def _restore_candidate_photo(candidate_id: str, raw_data: dict) -> Path | None:
    return restore_candidate_photo(DOCS_DIR, candidate_id, raw_data)


def _has_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_list_items(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if isinstance(item, str) and item.strip():
            return True
        if isinstance(item, dict) and any(
            _has_text(item.get(key))
            for key in (
                "name",
                "title",
                "degree",
                "institution",
                "company",
                "description",
                "value",
            )
        ):
            return True
    return False


def _has_candidate_certificates(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if isinstance(item, dict):
            if any(
                _has_text(item.get(key)) for key in ("id", "file_name", "file_path")
            ):
                return True
            if item:
                return True
        elif _has_text(item):
            return True
    return False


def _prefer_canonical_value(primary: Any, fallback: Any) -> Any:
    """Keep canonical profile data when present; only fall back to older resume JSON."""
    if _has_text(primary) or _has_list_items(primary):
        return primary
    if isinstance(primary, (int, float)) and primary is not None:
        return primary
    if primary is not None and primary != "":
        return primary
    return fallback


def _build_profile_strength_source(profile: dict, raw_data: dict | None = None) -> dict:
    """
    Build the profile view used for strength scoring.

    Canonical DB columns win over parsed_resume_json so stale resume snapshots
    cannot override richer profile data already stored in the candidate row.
    """
    raw = (
        raw_data
        if isinstance(raw_data, dict)
        else _parse_raw_data(profile.get("raw_data"))
    )
    parsed_resume = _parse_raw_data(profile.get("parsed_resume_json"))

    strength_profile = dict(profile)
    strength_profile["raw_data"] = raw

    fallback_map = {
        "name": parsed_resume.get("name"),
        "email": parsed_resume.get("email"),
        "phone": parsed_resume.get("phone"),
        "location": parsed_resume.get("location"),
        "headline": parsed_resume.get("headline"),
        "current_role": parsed_resume.get("current_role")
        or parsed_resume.get("headline"),
        "current_company": parsed_resume.get("current_company"),
        "summary": parsed_resume.get("summary") or parsed_resume.get("bio"),
        "experience_years": parsed_resume.get("experience_years"),
        "skills": parsed_resume.get("skills"),
        "work_experience": parsed_resume.get("work_experience"),
        "education": parsed_resume.get("education"),
        "certifications": parsed_resume.get("certifications"),
        "photo_url": parsed_resume.get("photo_url"),
    }

    for field, fallback in fallback_map.items():
        strength_profile[field] = _prefer_canonical_value(
            strength_profile.get(field), fallback
        )

    strength_profile["candidate_certificates"] = (
        profile.get("candidate_certificates") or []
    )

    return strength_profile


def _apply_profile_strength_test_override(candidate: dict, result: dict) -> dict:
    """Apply the temporary, candidate-specific effective Profile Strength override."""
    if os.environ.get(
        "EVE_ENABLE_PROFILE_STRENGTH_TEST_OVERRIDE", ""
    ).strip().lower() not in {"1", "true", "yes"}:
        return result
    if (
        str(candidate.get("id") or candidate.get("candidate_id") or "")
        != "53a744f8-3292-4339-8533-f9a2f2f93e96"
    ):
        return result

    # TODO: Remove this temporary test override after validating 90% job access.
    overridden = dict(result)
    overridden["percent"] = 90
    overridden["label"] = "Strong"
    overridden["profile_strength"] = {
        **(result.get("profile_strength") or {}),
        "percent": 90,
        "label": "Strong",
    }
    return overridden


async def _effective_profile_strength_percent(
    candidate_id: str, candidate: dict
) -> int:
    """Calculate the effective strength used to authorize job visibility."""
    from profile_strength_service import (
        calculate_profile_strength_v2,
    )

    scoring_candidate = dict(candidate)
    scoring_candidate["candidate_certificates"] = await _load_candidate_certificates(
        candidate_id
    )
    raw_data = _parse_raw_data(scoring_candidate.get("raw_data"))
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT * FROM candidate_preferences WHERE candidate_id = :cid LIMIT 1"
            ),
            {"cid": candidate_id},
        )
        prefs_row_result = row.mappings().fetchone()
    prefs_row = dict(prefs_row_result) if prefs_row_result else None

    result = calculate_profile_strength_v2(scoring_candidate, raw_data, prefs_row)
    effective_result = _apply_profile_strength_test_override(scoring_candidate, result)
    return effective_result["percent"]


def _has_work_experience(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if not isinstance(item, dict):
            continue
        if any(
            _has_text(item.get(key))
            for key in ("title", "company", "description", "summary")
        ):
            return True
    return False


def _has_photo(profile: dict, raw_data: dict) -> bool:
    return bool(_candidate_photo_url(profile, raw_data))


def _has_target_role(profile: dict, raw_data: dict) -> bool:
    return any(
        _has_text(value)
        for value in (
            profile.get("headline"),
            profile.get("current_role"),
        )
    ) or _has_list_items(raw_data.get("preferred_roles"))


_PROJECT_HINT_PATTERNS = (
    r"\bproject(?:s)?\b",
    r"\bportfolio\b",
    r"\bcase study\b",
    r"\binitiative(?:s)?\b",
    r"\bwork sample(?:s)?\b",
)


def _has_projects(profile: dict, raw_data: dict) -> bool:
    if _has_list_items(raw_data.get("projects")) or _has_list_items(
        profile.get("projects")
    ):
        return True

    project_summary = raw_data.get("project_summary") or raw_data.get(
        "projects_summary"
    )
    if _has_text(project_summary):
        return True

    voice_intake = raw_data.get("voice_intake")
    completed_turns = (voice_intake or {}).get("completed_turns") or []
    for turn in completed_turns:
        question = _clean_str((turn or {}).get("question"))
        answer = _clean_str((turn or {}).get("answer"))
        if not answer:
            continue
        if any(
            re.search(pattern, question, re.IGNORECASE)
            for pattern in _PROJECT_HINT_PATTERNS
        ):
            return True
        if any(
            re.search(pattern, answer, re.IGNORECASE)
            for pattern in _PROJECT_HINT_PATTERNS
        ):
            return True
    return False


def _has_preferences(profile: dict, raw_data: dict) -> bool:
    values = [
        profile.get("location"),
        raw_data.get("availability"),
        raw_data.get("location_preferences"),
        raw_data.get("work_type_preference"),
        raw_data.get("notice_period"),
        raw_data.get("salary_expectation"),
        raw_data.get("career_goals"),
        raw_data.get("target_industries"),
    ]
    return any(_has_text(v) or _has_list_items(v) for v in values)


PROFILE_STRENGTH_WEIGHTS = (
    ("name", 5),
    ("email", 5),
    ("photo", 5),
    ("work_experience", 15),
    ("skills", 15),
    ("target_role", 15),
    ("projects", 15),
    ("education", 10),
    ("certifications", 5),
    ("preferences", 10),
)


_FRESHER_ROLE_HINTS = (
    "student",
    "intern",
    "fresher",
    "graduate",
    "new grad",
    "entry level",
    "junior",
    "trainee",
)


def _is_fresher_profile(profile: dict, raw_data: dict) -> bool:
    """Best-effort fresher detection so missing work history is not penalized."""
    if _has_work_experience(
        profile.get("work_experience") or profile.get("experience")
    ):
        return False

    years = profile.get("experience_years")
    try:
        if years is not None and float(years) >= 2:
            return False
    except (TypeError, ValueError):
        pass

    role_text = " ".join(
        str(value).lower()
        for value in (
            profile.get("headline"),
            profile.get("current_role"),
            raw_data.get("current_role"),
        )
        if _has_text(value)
    )
    if any(hint in role_text for hint in _FRESHER_ROLE_HINTS):
        return True

    # If there is no work history and no strong seniority signal, treat the
    # profile as fresher so skills/education/projects can carry the score.
    return not role_text or not any(
        token in role_text
        for token in ("senior", "lead", "principal", "manager", "director")
    )


def _profile_strength_weights(profile: dict, raw_data: dict) -> dict[str, int]:
    weights = {name: weight for name, weight in PROFILE_STRENGTH_WEIGHTS}
    if not _is_fresher_profile(profile, raw_data):
        return weights

    weights["work_experience"] = 0
    weights["skills"] += 4
    weights["projects"] += 4
    weights["education"] += 2
    weights["certifications"] += 2
    weights["target_role"] += 2
    weights["preferences"] += 1
    return weights


def _calculate_profile_strength(
    profile: dict, raw_data: dict | None = None, prefs_row: dict | None = None
) -> tuple[int, str]:
    """Delegate to the new layered scoring engine. Returns (percent, label)."""
    from profile_strength_service import calculate_profile_strength_compat

    strength_profile = _build_profile_strength_source(profile, raw_data)
    return calculate_profile_strength_compat(
        strength_profile, strength_profile.get("raw_data"), prefs_row
    )


def _clean_str(value: Any) -> str:
    return " ".join(str(value).split()) if value is not None else ""


# High-level intake topics used as hints, not as hardcoded question wording.
VOICE_INTAKE_TOPICS = [
    "background_experience",
    "skills_technologies",
    "target_role",
    "career_preferences",
    "responsibilities_projects",
    "education_certifications",
    "availability_location",
]

# Backend-owned topic sequence.  VAPI/LLM supplies natural wording, while the
# resume state owns which unanswered topic comes next.
VOICE_INTAKE_TOPIC_QUESTIONS = {
    "background_experience": "Tell me about your background.",
    "skills_technologies": "What are your key skills?",
    "target_role": "What kind of role would you ideally like to move into next?",
}

VOICE_INTAKE_FALLBACK_NEXT_QUESTIONS = {
    "background_experience": VOICE_INTAKE_TOPIC_QUESTIONS["skills_technologies"],
    "skills_technologies": (
        "What kind of role would you ideally like to move into next?"
    ),
    "target_role": (
        "What kind of responsibilities and projects would you like to work on next?"
    ),
}

VOICE_INTAKE_TOTAL_QUESTIONS = len(VOICE_INTAKE_TOPICS)

# Setup/greeting questions that must never count as intake questions even though
# they end with "?".
_SETUP_QUESTION_PATTERNS = (
    r"^how are you",
    r"^how(?:'re| are) you doing",
    r"^how is your day going",
    r"^how'?s your day going",
    r"^what are you doing today",
    r"^what are you up to today",
    r"^are you ready",
    r"^are you there",
    r"^(?:hi|hello|hey)[,!]?",
    r"^(?:good (?:morning|afternoon|evening))[,!]?",
    r"^(?:nice to meet you|great to meet you)",
    r"^(?:shall we (?:get started|begin|start))",
    r"^(?:ready to (?:get started|begin|start))",
    r"^(?:can you hear me)",
)

# Candidate phrases that are clarification requests, not real answers.
_CLARIFICATION_PATTERNS = (
    r"^can you (?:please )?repeat(?: the question)?",
    r"^(?:could you )?(?:please )?repeat(?: that)?",
    r"^can you (?:please )?(?:re-?frame|rephrase|restate)(?: the question)?",
    (
        r"^(?:i )?(?:don'?t|cannot|can'?t) (?:understand|get|hear)"
        r"(?: (?:you|that|it|the question))?"
    ),
    (
        r"^(?:i )?(?:didn'?t|could not|couldn'?t) (?:understand|get|hear)"
        r"(?: (?:you|that|it|the question))?"
    ),
    (
        r"^(?:sorry[,.]? )?(?:i )?(?:don'?t|didn'?t) (?:understand|get)"
        r"(?: (?:you|that|it|the question))?"
    ),
    r"^(?:are you (?:there|still there))[?.]?",
    r"^(?:hello)[?!]?$",
    r"^(?:can you hear me)[?.]?",
    r"^(?:is (?:anyone|somebody) there)[?.]?",
    r"^(?:what did you say)[?.]?",
    r"^(?:i can'?t (?:hear|get) (?:you|that|it))[.?]?",
)


# Short acknowledgement phrases Eve uses that are NOT real intake questions.
_ACK_PREFIXES = (
    "thanks",
    "thank you",
    "great",
    "got it",
    "perfect",
    "noted",
    "understood",
    "awesome",
    "sounds good",
    "i see",
    "okay",
    "ok,",
    "alright",
    "sure",
    "absolutely",
    "wonderful",
    "nice",
    "good to know",
    "i'll note",
    "i've noted",
    "interesting",
    "that's useful",
)

# Exact-match acknowledgements that must NEVER become a pending_question.
_ACK_EXACT = frozenset(
    {
        "thanks",
        "thanks.",
        "thanks for that",
        "thanks for that.",
        "thanks for sharing",
        "thanks for sharing that",
        "thanks for sharing that.",
        "got it",
        "got it.",
        "great",
        "great.",
        "interesting",
        "interesting.",
        "understood",
        "understood.",
        "that's useful",
        "that's useful.",
        "thanks, that's useful.",
        "thanks, that's useful",
    }
)

_USER_ACK_PREFIXES = (
    "yes",
    "yeah",
    "yep",
    "yup",
    "ready",
    "i'm ready",
    "im ready",
    "sure",
    "absolutely",
    "okay",
    "ok",
    "of course",
    "sounds good",
)

_USER_ACK_EXACT = frozenset(
    {
        "doing good",
        "doing good what about you",
        "i'm good",
        "im good",
        "i am good",
        "i'm fine",
        "im fine",
        "fine",
        "good",
        "hello",
        "hi",
        "hey",
        "yes",
        "yes i'm ready",
        "yes im ready",
        "yes ready",
    }
)


def _is_acknowledgement(text: str) -> bool:
    """Return whether an assistant turn is a short acknowledgement."""
    t = text.lower().strip()
    if t in _ACK_EXACT:
        return True
    # Must be short and not end with a question mark to be an acknowledgement
    if "?" in t:
        return False
    if len(t) > 120:
        return False
    return any(t.startswith(p) for p in _ACK_PREFIXES)


def _is_brief_user_acknowledgement(text: str) -> bool:
    """Return whether a short setup answer should not count as progress."""
    t = _clean_str(text).lower().strip().rstrip(" .!?")
    if not t:
        return False
    if len(t) > 40:
        return False
    if t in _USER_ACK_EXACT:
        return True
    return any(t == p or t.startswith(f"{p} ") for p in _USER_ACK_PREFIXES)


def _is_setup_question(text: str) -> bool:
    """Return True if the text is a setup/greeting question (not an intake question)."""
    t = text.lower().strip()
    return any(re.search(p, t) for p in _SETUP_QUESTION_PATTERNS)


def _is_clarification_request(text: str) -> bool:
    """Return whether a candidate turn is a clarification or connection check."""
    t = _clean_str(text).lower().strip().rstrip(" .!?")
    if not t:
        return False
    # Must be short — real answers are longer
    if len(t) > 80:
        return False
    return any(re.search(p, t) for p in _CLARIFICATION_PATTERNS)


# Statement-form intake prompts that don't end with '?' but request information.
_INTAKE_STATEMENT_PATTERNS = (
    r"\btell me about (?:your|the) background\b",
    r"\btell me about yourself\b",
    r"\bdescribe your (?:background|experience|skills)\b",
    r"\bwalk me through your (?:background|experience|career)\b",
    r"\bshare (?:your|a bit about your) background\b",
)

_INTAKE_QUESTION_PATTERNS = (
    r"\bopportunit(?:y|ies)\b",
    r"\brole(?:s)?\b",
    r"\bjob(?:s)?\b",
    r"\bcareer(?:s)?\b",
    r"\bbackground\b",
    r"\bexperience\b",
    r"\bskill(?:s)?\b",
    r"\btechnolog(?:y|ies)\b",
    r"\bframework(?:s)?\b",
    r"\bproject(?:s)?\b",
    r"\bteam\b",
    r"\benvironment(?:s)?\b",
    r"\bresponsibilit(?:y|ies)\b",
    r"\bindustr(?:y|ies)\b",
    r"\blocation\b",
    r"\bremote\b",
    r"\bonsite\b",
    r"\beducation\b",
    r"\bdegree\b",
    r"\bcertification(?:s)?\b",
    r"\bavailability\b",
    r"\bnotice period\b",
    r"\bsalary\b",
    r"\bcompensation\b",
    r"\bcurrent (?:role|job|company)\b",
    r"\bnext (?:role|job|opportunity|move)\b",
)

_QUESTION_START_PATTERN = re.compile(
    r"\b(?:"
    r"what(?:'s| is| kind of| type of| would| do| are)?|"
    r"which|how|who|why|where|when|"
    r"tell me|can you|could you|would you|do you|are you|is your"
    r")\b",
    re.IGNORECASE,
)


_ASSISTANT_FRAGMENT_FILLERS = frozenset({"um", "uh", "er", "ah"})
_ASSISTANT_FRAGMENT_CONNECTORS = frozenset(
    {
        "using",
        "with",
        "for",
        "to",
        "in",
        "on",
        "at",
        "from",
        "about",
        "of",
        "and",
        "or",
        "but",
    }
)


def _normalize_assistant_question_clause(clause: str) -> str:
    """Clean a single assistant clause before question extraction."""
    text = _clean_str(clause)
    if not text:
        return ""

    lowered = text.lower().strip(" ,.-")
    if lowered in _ASSISTANT_FRAGMENT_FILLERS:
        return ""

    text = re.sub(r"\b(?:um|uh|er|ah)\b", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip(" ,.-")
    if not text:
        return ""

    lowered = text.lower()
    if lowered in _ASSISTANT_FRAGMENT_CONNECTORS:
        return lowered
    return text


def _normalize_extracted_question_text(question_text: str) -> str:
    """Normalize extracted assistant question text into one canonical question."""
    text = _clean_str(question_text)
    if not text:
        return ""

    clauses = [c.strip() for c in re.split(r"(?<=[?.!])\s+", text) if c.strip()]
    normalized_clauses = [
        _normalize_assistant_question_clause(clause) for clause in clauses
    ]
    text = " ".join(clause for clause in normalized_clauses if clause)
    text = re.sub(
        r"\s+[,.!?]+\s+(?=\b(?:using|with|for|to|in|on|at|from|about|of|and|or|but)\b)",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\b(?:using|with|for|to|in|on|at|from|about|of|and|or|but)\.\s+(?=\w)",
        lambda m: f"{m.group(0).split('.')[0]} ",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\b(?:um|uh|er|ah)\b", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip(" ,.-")
    return text


def _extract_question_from_assistant_turn(text: str) -> str | None:
    """
    Extract the actual intake question from an assistant turn.
    Handles both '?' questions and statement-form intake prompts.
    """
    cleaned = _clean_str(text)
    if not cleaned:
        return None

    # Connection/setup prompts are conversation scaffolding, not intake turns.
    # Check the complete assistant utterance before looking for question words;
    # otherwise "Are you ready?" is mistaken for the first intake question and
    # the candidate's short "Yes" is associated with the next real question.
    if _is_setup_question(cleaned) and not (
        any(re.search(p, cleaned.lower()) for p in _INTAKE_STATEMENT_PATTERNS)
        or any(re.search(p, cleaned.lower()) for p in _INTAKE_QUESTION_PATTERNS)
    ):
        return None

    clauses = [c.strip() for c in re.split(r"(?<=[?.!])\s+", cleaned) if c.strip()]
    intake_start_idx: int | None = None
    for idx, clause in enumerate(clauses):
        lowered = clause.lower().rstrip(" .!?")
        if any(
            re.search(p, lowered) for p in _INTAKE_STATEMENT_PATTERNS
        ) or _QUESTION_START_PATTERN.search(clause):
            intake_start_idx = idx
            break

    # Check statement-form intake prompts (e.g. "Tell me about your background.")
    for clause in reversed(clauses):
        lowered = clause.lower().rstrip(" .!?")
        if any(re.search(p, lowered) for p in _INTAKE_STATEMENT_PATTERNS):
            return clause

    question_clause = next(
        (clause for clause in reversed(clauses) if "?" in clause), ""
    )
    if not question_clause:
        if intake_start_idx is None:
            return None
        question_clause = " ".join(clauses[intake_start_idx:])

    question_text = question_clause[: question_clause.rfind("?") + 1]
    if question_text == question_clause and not question_text.endswith("?"):
        question_text = question_text.rstrip(" .!,-") + "?"
    matches = list(_QUESTION_START_PATTERN.finditer(question_text))
    if matches:
        first_match = matches[0]
        prefix = question_text[: first_match.start()].strip(" ,.-")
        prefix_word_count = len(re.findall(r"[a-zA-Z]+", prefix))
        if first_match.start() > 0 and prefix_word_count <= 5:
            question_text = question_text[first_match.start() :]

    if not _is_intake_question(question_text) and intake_start_idx is not None:
        question_text = _clean_str(" ".join(clauses[intake_start_idx:]))

    question_text = _normalize_extracted_question_text(question_text)
    if not question_text:
        return None

    for filler in (
        "Using",
        "With",
        "For",
        "To",
        "In",
        "On",
        "At",
        "From",
        "About",
        "Of",
        "And",
        "Or",
        "But",
    ):
        question_text = re.sub(rf"\b{filler}\b", filler.lower(), question_text)

    question_text = question_text[0].upper() + question_text[1:]

    if not question_text.endswith("?"):
        question_text = question_text.rstrip(".") + "?"
    if _is_setup_question(question_text):
        return None
    if _is_acknowledgement(question_text):
        return None
    if not _is_intake_question(question_text):
        return None
    return question_text


def _is_intake_question(text: str) -> bool:
    """Return whether an assistant question asks for career/profile information."""
    cleaned = _clean_str(text)
    if not cleaned:
        return False

    if _is_employment_gap_question(cleaned):
        return True
    lowered = cleaned.lower()
    if any(re.search(pattern, lowered) for pattern in _INTAKE_STATEMENT_PATTERNS):
        return True
    return any(re.search(pattern, lowered) for pattern in _INTAKE_QUESTION_PATTERNS)


def _is_employment_gap_question(text: str) -> bool:
    lowered = _clean_str(text).lower()
    if "gap" not in lowered:
        return False
    return (
        "what should i note" in lowered
        or "what happened" in lowered
        or "can you explain" in lowered
        or "tell me about" in lowered
        or "share" in lowered
    )


def _questions_are_rephrasing(q1: str, q2: str) -> bool:
    """
    Return True if q2 is likely a rephrasing of q1 (same topic, different wording).
    Heuristic: significant overlap in the shorter question's content words.
    """
    if not q1 or not q2:
        return False
    stop = {
        "a",
        "an",
        "the",
        "is",
        "are",
        "was",
        "were",
        "do",
        "does",
        "did",
        "you",
        "your",
        "me",
        "my",
        "i",
        "it",
        "in",
        "on",
        "at",
        "to",
        "of",
        "and",
        "or",
        "but",
        "for",
        "with",
        "that",
        "this",
        "what",
        "how",
        "would",
        "could",
        "can",
        "will",
        "like",
        "about",
        "any",
        "some",
    }
    w1 = {w for w in re.findall(r"[a-z]+", q1.lower()) if w not in stop and len(w) > 2}
    w2 = {w for w in re.findall(r"[a-z]+", q2.lower()) if w not in stop and len(w) > 2}
    if not w1 or not w2:
        return False
    overlap = len(w1 & w2)
    shorter = min(len(w1), len(w2))
    return overlap / shorter >= 0.4


def _question_in_completed_turns(question: str, completed_turns: list[dict]) -> bool:
    """Return True when question matches one of the completed turns."""
    cleaned_question = _clean_str(question)
    if not cleaned_question:
        return False

    for turn in completed_turns:
        turn_question = _clean_str(turn.get("question"))
        if not turn_question:
            continue
        if cleaned_question == turn_question:
            return True
        if _questions_are_rephrasing(cleaned_question, turn_question):
            return True
        if _questions_are_rephrasing(turn_question, cleaned_question):
            return True
    return False


def _looks_fragmentary_question(question: str) -> bool:
    """Identify short assistant fragments that are not active questions."""
    cleaned = _clean_str(question)
    if not cleaned:
        return False
    lowered = cleaned.lower()
    if any(re.search(p, lowered) for p in _INTAKE_STATEMENT_PATTERNS):
        return False
    if _QUESTION_START_PATTERN.search(cleaned):
        return False

    words = re.findall(r"[a-zA-Z]+", cleaned)
    if len(words) <= 6 and cleaned.endswith("?"):
        return True
    return len(words) <= 4


def _choose_active_current_question(current_question: str, next_question: str) -> str:
    """Prefer next_question when current_question is only a fragment."""
    cleaned_current = _clean_str(current_question)
    cleaned_next = _clean_str(next_question)
    if (
        cleaned_current
        and cleaned_next
        and _looks_fragmentary_question(cleaned_current)
    ):
        return cleaned_next
    return cleaned_current


def _voice_notes_from_transcript(transcript: str) -> list[dict]:
    """Parse speaker-labelled transcripts when explicit voice_notes are absent."""
    notes: list[dict] = []
    for raw_line in (transcript or "").splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        speaker, content = line.split(":", 1)
        role = speaker.strip().lower()
        text = content.strip()
        if not text:
            continue
        if role in {"assistant", "eve"}:
            notes.append({"role": "assistant", "text": text, "final": True})
        elif role in {"candidate", "user"}:
            notes.append({"role": "user", "text": text, "final": True})
    return notes


_VOICE_INTAKE_OFFTOPIC_PATTERNS = (
    r"\bappointment\b",
    r"\bcar\b",
    r"\bdoctor\b",
    r"\bdentist\b",
    r"\bclinic\b",
    r"\bhospital\b",
    r"\bmedication\b",
    r"\binsurance\b",
    r"\bpickup\b",
    r"\bdrop[- ]?off\b",
    r"\bcommute\b",
    r"\bschool\b",
    r"\bfamily\b",
    r"\bkid(?:s)?\b",
    r"\bhome\b",
    r"\blunch\b",
    r"\bdinner\b",
    r"\bweekend\b",
)

_VOICE_INTAKE_WORK_PATTERNS = (
    r"\bjob\b",
    r"\brole\b",
    r"\bwork\b",
    r"\bcareer\b",
    r"\bexperience\b",
    r"\bdeveloper\b",
    r"\bengineer\b",
    r"\bbackend\b",
    r"\bfrontend\b",
    r"\bjava\b",
    r"\bpython\b",
    r"\bspring\b",
    r"\bfastapi\b",
    r"\bproject\b",
    r"\btechnology\b",
    r"\bskills?\b",
    r"\bindustry\b",
    r"\bteam\b",
    r"\bapi\b",
)


def _candidate_fragment_is_off_topic(question: str, fragment: str) -> bool:
    """
    Best-effort filter for clearly unrelated candidate fragments.

    We only drop fragments when they look like logistics / personal questions and
    do not contain obvious work or career signals. Short but relevant fragments
    are preserved.
    """
    cleaned = _clean_str(fragment)
    if not cleaned:
        return False

    lowered = cleaned.lower()
    if any(re.search(pattern, lowered) for pattern in _VOICE_INTAKE_WORK_PATTERNS):
        return False

    off_topic_hits = sum(
        1 for pattern in _VOICE_INTAKE_OFFTOPIC_PATTERNS if re.search(pattern, lowered)
    )
    if off_topic_hits == 0:
        return False

    if lowered.endswith("?"):
        return True

    if re.search(
        r"^(do|does|did|is|are|was|were|can|could|would|will|should|have|has|had)\b",
        lowered,
    ):
        return True

    question_words = set(re.findall(r"[a-z]+", _clean_str(question).lower()))
    fragment_words = set(re.findall(r"[a-z]+", lowered))
    if question_words and fragment_words and len(question_words & fragment_words) == 0:
        return True

    return off_topic_hits >= 2


def _normalize_voice_notes(voice_notes: Any, transcript: str = "") -> list[dict]:
    if voice_notes:
        normalized: list[dict] = []
        for note in voice_notes:
            if isinstance(note, dict):
                normalized.append(
                    {
                        "role": note.get("role"),
                        "text": note.get("text", ""),
                        "final": note.get("final", True),
                    }
                )
            else:
                normalized.append(
                    {
                        "role": getattr(note, "role", None),
                        "text": getattr(note, "text", ""),
                        "final": getattr(note, "final", True),
                    }
                )
        return normalized
    return _voice_notes_from_transcript(transcript)


def _voice_intake_turn_pairs(
    voice_notes: Any, transcript: str = ""
) -> tuple[list[dict], str | None]:
    """
    Parse voice_notes into completed Q&A pairs.

    Rules:
    - Only final turns are considered.
    - Consecutive assistant fragments are combined before question detection.
    - An assistant turn that is a short acknowledgement does NOT start a new question;
      the previous real question remains active.
    - Any assistant turn containing a real question (ends with '?', not setup/greeting)
      is treated as an intake question — regardless of exact wording.
    - If a new question is a rephrasing of the current pending question, keep the
      original pending question text (do not create a new turn).
    - Consecutive user fragments belonging to the same answer are combined.
    - Candidate clarification requests ("Can you repeat?", "Are you there?", etc.)
      do NOT count as answers and do NOT clear the pending question.
    - User turns that occur before the first real question are discarded.
    - Returns (completed_pairs, pending_question) where pending_question is the last
      real assistant question that has not yet received a genuine user answer.
    """
    completed: list[dict] = []
    pending_question: str | None = None
    answer_parts: list[str] = []
    # Buffer consecutive assistant fragments so multi-fragment questions are combined
    assistant_buffer: list[str] = []

    def _flush_assistant_buffer() -> None:
        """Process buffered assistant fragments as one combined turn."""
        nonlocal pending_question, answer_parts
        if not assistant_buffer:
            return
        combined = " ".join(assistant_buffer)
        assistant_buffer.clear()

        if _is_acknowledgement(combined):
            return

        detected_q = _extract_question_from_assistant_turn(combined)
        if detected_q:
            # Check if this is a rephrasing of the current pending question
            if pending_question and _questions_are_rephrasing(
                pending_question, detected_q
            ):
                # Same question rephrased — keep original pending question, don't flush
                return
            # New real question: flush any accumulated answer first
            if answer_parts and pending_question:
                accumulated_answer = " ".join(answer_parts)
                # VAPI can emit a broad role prompt immediately before the
                # actual background prompt.  If the fragments clearly answer
                # background/experience (rather than role preference), carry
                # them forward so they stay attached to the first real intake
                # question.  This also keeps consecutive fragments together.
                answer_lower = accumulated_answer.lower()
                background_answer = (
                    bool(re.search(r"\b\d+\s+years?\b", answer_lower))
                    or "worked at" in answer_lower
                    or "working at" in answer_lower
                    or "built a product" in answer_lower
                )
                pending_is_role_prompt = bool(
                    re.search(r"\brole|opportunit|target", pending_question.lower())
                )
                next_is_background_prompt = bool(
                    re.search(r"\bbackground|experience|career", detected_q.lower())
                )
                if not (
                    background_answer
                    and pending_is_role_prompt
                    and next_is_background_prompt
                ):
                    completed.append(
                        {
                            "question": pending_question,
                            "answer": accumulated_answer,
                        }
                    )
                answer_parts = []
                if (
                    background_answer
                    and pending_is_role_prompt
                    and next_is_background_prompt
                ):
                    answer_parts.append(accumulated_answer)
            pending_question = detected_q
        else:
            # Non-question assistant chatter should not disturb the active intake
            # question. This includes setup/greeting context and profile statements.
            pass

    for note in _normalize_voice_notes(voice_notes, transcript):
        role = note.get("role")
        text = note.get("text", "")
        is_final = note.get("final", True)

        if not is_final:
            continue

        cleaned = _clean_str(text)
        if not cleaned:
            continue

        if role == "assistant":
            assistant_buffer.append(cleaned)
        elif role == "user":
            # Flush buffered assistant text before processing user turn
            _flush_assistant_buffer()

            if _is_brief_user_acknowledgement(cleaned):
                continue
            if _is_clarification_request(cleaned):
                # Keep pending_question active; do not count as an answer
                continue
            if pending_question and _candidate_fragment_is_off_topic(
                pending_question, cleaned
            ):
                continue
            if pending_question:
                answer_parts.append(cleaned)
            # else: before first real question — discard

    # Flush any remaining assistant buffer
    _flush_assistant_buffer()

    # Flush any trailing answer that hasn't been closed yet
    if answer_parts and pending_question:
        completed.append(
            {
                "question": pending_question,
                "answer": " ".join(answer_parts),
            }
        )
        pending_question = None

    return completed, pending_question


def _next_voice_intake_question(
    completed_turns: list[dict], pending_question: str | None = None
) -> str | None:
    """Return the pending question, or None for LLM selection."""
    return pending_question or None


# ---------- LLM-driven intake analysis ----------

VOICE_INTAKE_ANALYZE_SYSTEM = (
    "You are an expert recruitment assistant analyzing a voice inta"
    "ke conversation.\n\nYou will receive:\n- candidate_profile: exist"
    "ing resume/profile data already known\n- conversation: the voic"
    "e intake conversation so far (Q&A pairs already completed + an"
    "y partial answer)\n- intake_topics: high-level topics that shou"
    "ld be covered\n\nYour job:\n1. Determine what information is alre"
    "ady known (from profile OR conversation)\n2. Identify what was "
    "newly provided in the conversation\n3. Identify which intake to"
    "pics are still genuinely missing\n4. Determine if the current p"
    "ending question has been answered\n5. Suggest the single most u"
    "seful next question to ask (or null if all topics covered)\n\nAP"
    "PLICATION-CONTROLLED VOICE INTAKE SEQUENCE:\nThe application co"
    "ntrols which voice-intake topic/question is currently\nunanswer"
    "ed. If an application-provided next question is present in the"
    "\nconversation context, treat it as authoritative: ask that que"
    "stion, do not\nskip it or substitute a different work-preferenc"
    "e, role, salary, or location\nquestion. You may phrase it natur"
    "ally while preserving its meaning, and ask\nonly one question. "
    "The application sequence normally proceeds through why the\ncan"
    "didate is looking, background/current work, skills/technologie"
    "s, desired\nrole/career direction, preferences, goals, addition"
    "al professional detail,\ncareer-gap clarification, and completi"
    "on; skip topics already known or\nanswered. After background/cu"
    "rrent work, skills/technologies normally comes\nnext unless the"
    " application explicitly supplies another unanswered question.\n"
    "\nRules:\n- Process the newest candidate answer first. Treat it "
    "as the source of truth\n  for the question the candidate just a"
    "nswered, even if an older persisted\n  current_question points "
    "to a different topic. Save/merge that answer before\n  choosing"
    " the next question.\n- Never discard a meaningful answer merely"
    " because it does not match a stale\n  current_question. Classif"
    "y it against all intake topics, acknowledge it, and\n  only the"
    "n continue with the oldest genuinely missing topic.\n- Do NOT a"
    "sk about information already present in the candidate profile\n"
    "- Do NOT create duplicate questions for the same topic\n- A top"
    "ic is covered if the candidate provided meaningful information"
    " about it anywhere in the conversation or profile\n- Before com"
    "pleting career_preferences/availability_location, explicitly c"
    "ollect any still-unknown work mode (Remote/Hybrid/On-site/Flex"
    "ible), employment type, preferred locations, expected salary, "
    "and relocation preference. A candidate may decline a field; re"
    "cord that rather than guessing.\n- Employment history is not co"
    "mplete until every newly introduced or updated job has a start"
    ' date. For a current job, ask "When did you start working as <'
    'role>?" when missing and record end_date exactly as "Present".'
    " For a previous job, collect both start and end dates. Do not "
    "complete the employment-history topic while these dates are mi"
    "ssing unless the candidate explicitly cannot provide them.\n- B"
    "efore accepting any new work or education record, compare its "
    "start/end period with every saved record in that section. If p"
    "eriods overlap, or if more than one record would be current (e"
    "nd_date Present), do not save it yet. Tell the candidate which"
    " records overlap and ask whether they were concurrent or which"
    " dates should be corrected. This confirmation is required for "
    "both work experience and education.\n- next_question must be a "
    "natural, conversational question — not a hardcoded template\n- "
    "If all important topics are covered, set next_question to null"
    ' and completed to true\n\nReturn ONLY valid JSON:\n{\n  "known_top'
    'ics": ["topic1", "topic2"],\n  "missing_topics": ["topic3"],\n  '
    '"newly_provided": {"topic": "summary of what candidate said"},'
    '\n  "current_question_answered": true,\n  "next_question": "What'
    ' kind of backend role are you targeting next?",\n  "completed":'
    " false\n}"
)


async def _llm_analyze_intake(
    candidate_profile: dict,
    completed_turns: list[dict],
    pending_question: str | None,
    partial_answer: str = "",
    authoritative_next_question: str | None = None,
    vapi_call_id: str | None = None,
    *,
    endpoint: str,
    session_id: str | None = None,
    request_id: str | None = None,
) -> dict:
    """Ask the LLM to determine what's known, what's missing, and what to ask next."""
    raw_data = _parse_raw_data(candidate_profile.get("raw_data"))
    profile_summary = {
        "name": candidate_profile.get("name") or candidate_profile.get("name"),
        "current_role": candidate_profile.get("current_role")
        or candidate_profile.get("headline"),
        "current_company": candidate_profile.get("current_company"),
        "experience_years": candidate_profile.get("experience_years"),
        "skills": candidate_profile.get("skills") or [],
        # Include the complete timeline evidence.  Sending only title/company
        # made the analyzer believe resume dates were missing and caused it to
        # repeat the employment-date question.
        "work_experience": [
            {
                "title": w.get("title"),
                "company": w.get("company"),
                "start_date": w.get("start_date") or w.get("start") or "",
                "end_date": w.get("end_date") or w.get("end") or "",
                "dates": w.get("dates") or "",
                "is_current": w.get("is_current") is True,
            }
            for w in (candidate_profile.get("work_experience") or [])[:10]
            if isinstance(w, dict)
        ],
        "education": [
            {"degree": e.get("degree"), "institution": e.get("institution")}
            for e in (candidate_profile.get("education") or [])[:2]
        ],
        "summary": candidate_profile.get("summary") or "",
        "preferred_roles": candidate_profile.get("preferred_roles") or [],
        "preferred_locations": (
            candidate_profile.get("preferred_locations")
            or raw_data.get("preferred_locations")
            or raw_data.get("location_preferences")
            or []
        ),
        "availability": candidate_profile.get("availability") or "",
        "salary_expectation": candidate_profile.get("salary_expectation")
        or raw_data.get("salary_expectation")
        or "",
    }

    context = {
        "candidate_profile": profile_summary,
        # The final turn is the candidate's newest answer. Keep it last and
        # make that ordering explicit so a stale persisted question cannot
        # take precedence over the candidate's latest supplied detail.
        "conversation": completed_turns,
        "pending_question": pending_question,
        "partial_answer": partial_answer,
        "voice_intake_next_question": authoritative_next_question or "",
        "intake_topics": VOICE_INTAKE_TOPICS,
    }

    try:
        resp = await openai_client.chat.completions.create(
            model=SARVAM_MODEL,
            messages=[
                {"role": "system", "content": VOICE_INTAKE_ANALYZE_SYSTEM},
                {"role": "user", "content": json.dumps(context)[:6000]},
            ],
            temperature=0,
            response_format={"type": "json_object"},
            _telemetry={
                "workflow": "voice_intake_analysis",
                "function_name": "_llm_analyze_intake",
                "endpoint": endpoint,
                "vapi_call_id": vapi_call_id,
                "session_id": session_id,
                "request_id": request_id,
            },
        )
        return json.loads(resp.choices[0].message.content or "{}")
    except Exception as e:
        logger.warning("[voice-intake] LLM analysis failed: %s", e)
        return {}


def _merge_voice_intake_topic_list(existing_values: Any, new_values: Any) -> list[str]:
    """
    Preserve persisted topic state when the incoming LLM analysis is missing or
    empty, while still using any new non-empty analysis.
    """
    if isinstance(new_values, list) and new_values:
        source = new_values
    elif isinstance(existing_values, list):
        source = existing_values
    else:
        source = []

    merged: list[str] = []
    seen: set[str] = set()
    for value in source:
        if not isinstance(value, str):
            continue
        cleaned = value.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        merged.append(cleaned)
    return merged


def _voice_intake_turns_to_transcript(completed_turns: list[dict]) -> str:
    """
    Reconstruct a cleaned transcript from completed turns.
    This intentionally excludes raw interrupted/off-topic fragments so profile
    extraction only sees the normalized conversational content.
    """
    lines: list[str] = []
    for turn in completed_turns:
        question = _clean_str(turn.get("question"))
        answer = _clean_str(turn.get("answer"))
        if question:
            lines.append(f"Assistant: {question}")
        if answer:
            lines.append(f"Candidate: {answer}")
    return "\n".join(lines)


def _promote_active_voice_question(
    current_question: str,
    next_question: str,
    completed_turns: list[dict],
) -> tuple[str, str]:
    """
    Keep the unanswered active question in current_question and ensure answered
    questions never remain there.
    """
    current = _clean_str(current_question)
    next_q = _clean_str(next_question)

    current_answered = _question_in_completed_turns(current, completed_turns)
    next_answered = _question_in_completed_turns(next_q, completed_turns)

    if current and current_answered:
        if next_q and not next_answered:
            current = next_q
        else:
            current = ""
    elif not current and next_q and not next_answered:
        current = next_q
        next_q = ""

    if current and next_q and _questions_are_rephrasing(current, next_q):
        # `next_question` is application-controlled canonical state.  A
        # spoken/LLM rephrasing may become the active current wording, but it
        # must not erase the canonical upcoming question from the resume.
        pass

    return current, next_q


def _merge_completed_turns(
    existing_turns: list[dict], new_turns: list[dict]
) -> list[dict]:
    """
    Return the union of existing and new completed turns.

    We dedupe by question text, but also treat rephrased questions as the same
    turn so repeated cumulative voice_notes do not create duplicates. Existing
    turns remain the source of truth unless the new answer is a longer cumulative
    version of the same turn.
    """
    merged = [dict(t) for t in existing_turns if _clean_str(t.get("question"))]

    def _find_match(question: str) -> int | None:
        for idx, existing in enumerate(merged):
            existing_q = _clean_str(existing.get("question"))
            if not existing_q:
                continue
            if existing_q == question:
                return idx
            if _questions_are_rephrasing(
                existing_q, question
            ) or _questions_are_rephrasing(question, existing_q):
                return idx
        return None

    for turn in new_turns:
        question = _clean_str(turn.get("question"))
        answer = _clean_str(turn.get("answer"))
        if not question:
            continue

        match_idx = _find_match(question)
        if match_idx is None:
            merged.append({"question": question, "answer": answer})
            continue

        existing = merged[match_idx]
        existing_answer = _clean_str(existing.get("answer"))
        if not existing_answer:
            existing["answer"] = answer
            continue
        if not answer or answer == existing_answer:
            continue
        if len(answer) > len(existing_answer) and existing_answer in answer:
            existing["answer"] = answer
        elif len(existing_answer) > len(answer) and answer in existing_answer:
            continue
        elif answer not in existing_answer:
            existing["answer"] = f"{existing_answer} {answer}".strip()
    return merged


def _build_voice_intake_resume_from_notes(
    voice_notes: Any,
    transcript: str = "",
    existing_resume: dict | None = None,
    candidate_profile: dict | None = None,
    llm_analysis: dict | None = None,
    preserve_authoritative_next: bool = True,
) -> dict:
    """
    Build the voice intake resume state from conversation notes.
    Uses LLM analysis when available; falls back to structural parsing.

    completed_turns is ALWAYS the union of previously persisted turns and
    newly parsed turns — never a replacement.
    """
    new_turns, pending_question = _voice_intake_turn_pairs(voice_notes, transcript)

    existing_turns = (existing_resume or {}).get("completed_turns") or []
    normalized_incoming_notes = _normalize_voice_notes(voice_notes, transcript)
    source_turns = (
        _merge_completed_turns(existing_turns, new_turns)
        if existing_turns
        else list(new_turns)
    )
    completed_turns = [
        {
            "question": _clean_str(turn.get("question")),
            "answer": _clean_str(turn.get("answer")),
        }
        for turn in source_turns
        if _clean_str(turn.get("question"))
    ]
    progress = len(completed_turns)

    # Prefer LLM-derived state; fall back to persisted state; fall back to parsed state
    existing_next_q = (existing_resume or {}).get("next_question") or ""
    existing_current_q = (existing_resume or {}).get("current_question") or ""
    existing_missing = (existing_resume or {}).get("missing_topics") or []
    existing_known = (existing_resume or {}).get("known_topics") or []
    existing_status = str(
        (existing_resume or {}).get("status") or "in_progress"
    ).lower()

    answered_question = _question_in_completed_turns(
        existing_current_q, completed_turns
    )

    if llm_analysis:
        llm_next_q = _clean_str(llm_analysis.get("next_question"))
        # A persisted application question is authoritative.  Re-running the
        # LLM while processing the same cumulative transcript must not replace
        # it with a newly inferred topic.
        next_question = existing_next_q or (
            llm_next_q if "next_question" in llm_analysis else ""
        )
        # An LLM may report that there is nothing else to ask for setup-only
        # chatter.  That is not an intake completion: completion requires at
        # least one genuine, answered intake turn.
        is_completed = bool(llm_analysis.get("completed")) and bool(completed_turns)
        missing_topics = _merge_voice_intake_topic_list(
            existing_missing, llm_analysis.get("missing_topics")
        )
        known_topics = _merge_voice_intake_topic_list(
            existing_known, llm_analysis.get("known_topics")
        )
        incoming_matches_existing = bool(existing_turns) and completed_turns == [
            {
                "question": _clean_str(turn.get("question")),
                "answer": _clean_str(turn.get("answer")),
            }
            for turn in existing_turns
            if _clean_str(turn.get("question"))
        ]
        if (
            llm_analysis.get("completed")
            and not pending_question
            and not incoming_matches_existing
        ):
            missing_topics = []
            is_completed = True
    else:
        next_question = existing_next_q
        missing_topics = existing_missing
        known_topics = existing_known
        is_completed = False

    # The question sequence advances by intake topic, not by whichever prompt
    # the model happened to select from the candidate's extracted facts.  In
    # particular, background is followed by skills; later topics remain fully
    # dynamic.  This keeps the assistant's final background prompt separate
    # from the next unanswered question.
    if (
        completed_turns
        and not existing_next_q
        and _normalize_profile_key(completed_turns[-1].get("question"))
        == _normalize_profile_key(VOICE_INTAKE_TOPIC_QUESTIONS["background_experience"])
    ):
        next_question = VOICE_INTAKE_TOPIC_QUESTIONS["skills_technologies"]

    # The active question and the canonical next question are separate state.
    # If analysis supplied an open question but omitted its canonical successor,
    # preserve a backend-owned successor instead of serializing an incomplete
    # in-progress resume.  This does not alter transcript reconstruction.
    if (
        not next_question
        and completed_turns
        and not (llm_analysis and llm_analysis.get("completed"))
    ):
        latest_key = _normalize_profile_key(completed_turns[-1].get("question"))
        for topic, question in VOICE_INTAKE_TOPIC_QUESTIONS.items():
            if latest_key == _normalize_profile_key(question):
                next_question = VOICE_INTAKE_FALLBACK_NEXT_QUESTIONS.get(topic)
                break
        # The first role question has several canonical phrasings in persisted
        # VAPI conversations.  They all advance to the same next topic.
        if not next_question and "role" in latest_key and "target" in latest_key:
            next_question = VOICE_INTAKE_FALLBACK_NEXT_QUESTIONS["target_role"]

    completion_ready = (
        bool(llm_analysis and llm_analysis.get("completed"))
        and bool(completed_turns)
        and not next_question
        and not pending_question
    )
    persisted_turn_questions = {
        _normalize_profile_key(turn.get("question"))
        for turn in existing_turns
        if _clean_str(turn.get("question"))
    }
    reconstructed_turn_questions = {
        _normalize_profile_key(turn.get("question"))
        for turn in completed_turns
        if _clean_str(turn.get("question"))
    }
    completed_state_unchanged = (
        existing_status == "completed"
        and bool(completed_turns)
        and reconstructed_turn_questions == persisted_turn_questions
    )

    # Preserve the existing state machine's completion decision, but do not let
    # stale persisted missing_topics block the final transition once the last
    # required question has been answered.
    if completion_ready:
        is_completed = True
        missing_topics = []
    elif (missing_topics or pending_question) and (
        existing_status != "completed" or pending_question
    ):
        is_completed = False

    current_question = pending_question
    if not current_question and existing_current_q and not answered_question:
        current_question = existing_current_q
    if (
        not current_question
        and answered_question
        and next_question
        and not _question_in_completed_turns(next_question, completed_turns)
    ):
        current_question = next_question
    if (
        not current_question
        and next_question
        and not _question_in_completed_turns(next_question, completed_turns)
    ):
        # Keep the active application question visible after cumulative-turn
        # merging.  It remains next_question as well so callers retain the
        # distinction between active and upcoming state.
        current_question = next_question
    promoted_current = _choose_active_current_question(
        current_question or "", next_question or ""
    )
    if promoted_current and promoted_current != current_question:
        current_question = promoted_current
    # Never infer a country from a city or state. Once a location answer has
    # been collected, require an explicit country confirmation unless one is
    # already present in the canonical profile/raw data.
    profile_raw = _parse_raw_data((candidate_profile or {}).get("raw_data"))
    known_country = (
        (candidate_profile or {}).get("country_code")
        or (candidate_profile or {}).get("country")
        or profile_raw.get("country_code")
        or profile_raw.get("country")
    )
    location_turn = next(
        (
            turn
            for turn in reversed(completed_turns)
            if "location" in _normalize_profile_key(turn.get("question"))
            or (
                "city" in _normalize_profile_key(turn.get("question"))
                and "country" in _normalize_profile_key(turn.get("question"))
            )
        ),
        None,
    )
    if location_turn and _clean_str(location_turn.get("answer")) and not known_country:
        current_question = (
            "And which country is that in?"
            if "city" in _normalize_profile_key(location_turn.get("question"))
            else "Which country are you currently based in?"
        )
        next_question = ""
        is_completed = False
    if (
        current_question
        and next_question
        and _questions_are_rephrasing(current_question, next_question)
        # An empty LLM analysis is a retry/failure signal, not a new state
        # decision.  Keep the persisted canonical next question intact even
        # when persisted current_question contains the same prompt.
        and not (existing_next_q and llm_analysis == {})
    ):
        # Once the unanswered question is promoted to the active slot, it is
        # no longer also an upcoming question.  Keeping both fields populated
        # makes disconnect/resume state appear to contain a duplicate prompt.
        next_question = ""
    genuinely_new_completed_transcript = (
        bool(llm_analysis and llm_analysis.get("completed"))
        and bool(completed_turns)
        and bool(existing_turns)
        and not pending_question
        and completed_turns
        != [
            {
                "question": _clean_str(turn.get("question")),
                "answer": _clean_str(turn.get("answer")),
            }
            for turn in existing_turns
            if _clean_str(turn.get("question"))
        ]
    )
    if genuinely_new_completed_transcript:
        # A genuinely new, complete transcript is allowed to finish the
        # intake; do not inherit the prior interrupted resume's active state.
        is_completed = True
        current_question = None
        next_question = None
    elif completed_state_unchanged and not pending_question:
        # A fresh LLM pass can reconstruct an intake question from the old
        # cumulative notes.  With no new canonical turn, it is stale
        # reconstruction rather than a newly unanswered required question.
        is_completed = True
        current_question = None
        next_question = None
    # An active question always keeps the intake resumable.  `current_question`
    # is application state, not evidence that the overall intake is complete.
    if (
        current_question
        and not genuinely_new_completed_transcript
        and not (existing_status == "completed" and not pending_question)
    ):
        is_completed = False
    elif existing_status == "completed" and not pending_question and completed_turns:
        # A later, non-idempotent transcript may contain no new canonical turn
        # while continuing an intake that was already completed.  Reuse that
        # persisted terminal state instead of reopening it from a fresh LLM
        # interpretation, including when that interpretation reconstructed a
        # stale active/next question.
        is_completed = True
        current_question = None
        next_question = None
    if (
        not is_completed
        and completed_turns
        and not current_question
        and not next_question
        and not pending_question
    ):
        # If the state machine has no active question left, normalize any stale
        # persisted in_progress snapshot into the completed form.
        is_completed = True
        missing_topics = []

    # A completed intake may be submitted again with additional commentary.
    # Preserve its terminal state only after reconstruction confirms that the
    # new transcript did not leave a pending question or canonical next topic.
    # This is deliberately narrower than carrying forward the old status: a
    # genuinely new pending question must still reopen the intake.
    if (
        existing_status == "completed"
        and completed_turns
        and not pending_question
        and not next_question
    ):
        is_completed = True
        missing_topics = []

    completed_turn_answers = {
        _normalize_profile_key(turn.get("question")): _clean_str(turn.get("answer"))
        for turn in completed_turns
        if _clean_str(turn.get("question")) and _clean_str(turn.get("answer"))
    }
    employment_gap = (
        _detect_employment_gap(candidate_profile or {}) if candidate_profile else None
    )
    employment_gaps = [
        dict(g)
        for g in ((existing_resume or {}).get("employment_gaps") or [])
        if isinstance(g, dict)
    ]
    for gap in employment_gaps:
        question_key = _normalize_profile_key(gap.get("question"))
        answered_text = completed_turn_answers.get(question_key)
        if answered_text and not _clean_str(gap.get("answer")):
            gap["answer"] = answered_text

    def _answer_after_gap_question(question_text: str) -> str:
        question_key = _normalize_profile_key(question_text)
        for index, note in enumerate(normalized_incoming_notes):
            if _normalize_profile_key(note.get("text")) != question_key:
                continue
            if note.get("role") != "assistant":
                continue
            for follower in normalized_incoming_notes[index + 1 :]:
                if follower.get("role") != "user":
                    continue
                answer = _clean_str(follower.get("text"))
                if answer:
                    return answer
        return ""

    if employment_gap:
        existing_gap = next(
            (
                gap
                for gap in employment_gaps
                if _normalize_profile_key(gap.get("gap_key"))
                == _normalize_profile_key(employment_gap["gap_key"])
            ),
            None,
        )
        if existing_gap and _clean_str(existing_gap.get("answer")):
            employment_gap = None
        else:
            matched_gap_question = (
                existing_gap.get("question")
                if existing_gap
                else employment_gap["question"]
            )
            gap_answer = _clean_str(existing_gap.get("answer")) if existing_gap else ""
            if not gap_answer and matched_gap_question:
                gap_answer = _answer_after_gap_question(matched_gap_question)
                if gap_answer and existing_gap:
                    existing_gap["answer"] = gap_answer

            if gap_answer:
                employment_gap = None
                if _normalize_profile_key(
                    current_question or ""
                ) == _normalize_profile_key(matched_gap_question):
                    current_question = None
                if _normalize_profile_key(
                    next_question or ""
                ) == _normalize_profile_key(matched_gap_question):
                    next_question = ""
                # Mark gap as explained in employment_gaps list
                if existing_gap:
                    existing_gap["status"] = "explained"
            else:
                # Gap is unanswered — mandatory: override current/next question
                is_completed = False
                gap_q = employment_gap["question"]
                missing_topics = _merge_voice_intake_topic_list(
                    missing_topics, ["employment_gap"]
                )
                if existing_gap:
                    existing_gap["question"] = gap_q
                    existing_gap["gap_days"] = employment_gap["gap_days"]
                    existing_gap["previous_label"] = employment_gap["previous_label"]
                    existing_gap["current_label"] = employment_gap["current_label"]
                    existing_gap["previous_end_label"] = employment_gap[
                        "previous_end_label"
                    ]
                    existing_gap["current_start_label"] = employment_gap[
                        "current_start_label"
                    ]
                    existing_gap.setdefault("status", "unanswered")
                    answered_text = completed_turn_answers.get(
                        _normalize_profile_key(gap_q)
                    )
                    if answered_text:
                        existing_gap["answer"] = answered_text
                        existing_gap["status"] = "explained"
                        employment_gap = None
                else:
                    employment_gaps.append(
                        {
                            "gap_key": employment_gap["gap_key"],
                            "question": gap_q,
                            "gap_days": employment_gap["gap_days"],
                            "previous_label": employment_gap["previous_label"],
                            "current_label": employment_gap["current_label"],
                            "previous_end_label": employment_gap["previous_end_label"],
                            "current_start_label": employment_gap[
                                "current_start_label"
                            ],
                            "status": "unanswered",
                        }
                    )
                # Mandatory: gap question takes priority over any other question
                if employment_gap is not None:
                    current_question = gap_q
                    next_question = ""

    status = "completed" if is_completed else "in_progress"
    if is_completed:
        current_question = None
        next_question = None

    resume: dict = {
        "status": status,
        "progress": progress,
        "voice_notes": _normalize_voice_notes(voice_notes, transcript)
        or (existing_resume or {}).get("voice_notes")
        or [],
        "completed_turns": completed_turns,
        "has_open_question": bool(current_question or next_question),
        "known_topics": known_topics,
        "missing_topics": missing_topics,
    }
    if employment_gaps:
        resume["employment_gaps"] = employment_gaps
    if completed_turns:
        resume["latest_completed_question"] = completed_turns[-1]["question"]
        resume["latest_completed_answer"] = completed_turns[-1]["answer"]
    # Keep the canonical state shape stable for persistence and response
    # serialization, including empty terminal values.
    resume["next_question"] = next_question or None
    resume["current_question"] = current_question or None

    return resume


def _build_voice_intake_resume(profile: dict) -> dict | None:
    raw_data = _parse_raw_data(profile.get("raw_data"))
    voice_intake = _parse_raw_data(raw_data.get("voice_intake"))
    if not voice_intake:
        return None
    status = str(voice_intake.get("status") or "").lower()
    if status == "completed":
        return None
    status = "in_progress"

    saved_completed_turns = voice_intake.get("completed_turns") or []
    saved_progress = voice_intake.get("progress")
    saved_next_question = voice_intake.get("next_question")
    saved_current_question = voice_intake.get("current_question")
    saved_missing_topics = voice_intake.get("missing_topics") or []
    saved_known_topics = voice_intake.get("known_topics") or []

    if saved_completed_turns:
        completed_turns = saved_completed_turns
        progress = (
            int(saved_progress) if saved_progress is not None else len(completed_turns)
        )
        current_question = (
            saved_current_question
            if not _question_in_completed_turns(saved_current_question, completed_turns)
            else None
        )
        next_question = saved_next_question
    else:
        voice_notes = voice_intake.get("voice_notes") or []
        completed_turns, pending_question = _voice_intake_turn_pairs(voice_notes)
        progress = (
            int(saved_progress) if saved_progress is not None else len(completed_turns)
        )
        current_question = pending_question
        if (
            not current_question
            and saved_current_question
            and not _question_in_completed_turns(
                saved_current_question, completed_turns
            )
        ):
            current_question = saved_current_question
        next_question = saved_next_question

    current_question, next_question = _promote_active_voice_question(
        current_question or "", next_question or "", completed_turns
    )

    resume = {
        "status": status,
        "progress": progress,
        "completed_turns": completed_turns,
        "has_open_question": bool(current_question or next_question),
        "missing_topics": saved_missing_topics,
        "known_topics": saved_known_topics,
    }
    if completed_turns:
        resume["latest_completed_question"] = completed_turns[-1]["question"]
        resume["latest_completed_answer"] = completed_turns[-1]["answer"]
    resume["next_question"] = next_question or None
    resume["current_question"] = current_question or None
    return resume


async def _save_voice_intake_resume(candidate_id: str, resume: dict) -> None:
    async with SessionLocal() as db:
        await db.execute(
            text("""
                UPDATE candidates
                SET raw_data = jsonb_set(
                        COALESCE(raw_data, '{}'::jsonb),
                        '{voice_intake}',
                        CAST(:voice_intake AS jsonb),
                        true
                    ),
                    updated_at = now(),
                    updated_by_source = 'eve_voice'
                WHERE id = :cid
            """),
            {"voice_intake": json.dumps(resume), "cid": candidate_id},
        )
        await db.commit()
    await profile_cache.invalidate(candidate_id)


INTAKE_TOPIC_PRIORITY = (
    "name",
    "location",
    "bio",
    "current_role",
    "current_company",
    "experience_years",
    "skills",
    "work_experience",
    "preferred_roles",
    "preferred_locations",
    "remote_preference",
    "employment_types",
    "willing_to_relocate",
    "open_to_opportunities",
    "notice_period",
    "expected_salary",
    "education",
    "certifications",
    "projects",
)
_PROFILE_FIELD_TOPICS = {
    "current_role": "current_role",
    "current_company": "current_company",
    "experience_years": "experience_years",
    "skills": "skills",
    "preferred_roles": "preferred_roles",
    "preferred_locations": "preferred_locations",
    "remote_preference": "remote_preference",
    "notice_period": "notice_period",
    "availability": "notice_period",
    "expected_salary": "expected_salary",
    "education": "education",
    "certifications": "certifications",
    "projects": "projects",
}


def _stable_intake_topic(question: str) -> str:
    q = _clean_str(question).lower()
    rules = (
        ("notice_period", ("notice period", "available to start", "availability")),
        (
            "employment_types",
            (
                "employment type",
                "kind of employment",
                "full-time",
                "full time",
                "part-time",
                "part time",
                "contract",
                "freelance",
            ),
        ),
        (
            "willing_to_relocate",
            (
                "relocat",
                "move for a job",
                "outside your current city",
                "different city",
            ),
        ),
        (
            "open_to_opportunities",
            (
                "open to new opportun",
                "open to opportunities",
                "looking for work",
                "seeking opportunities",
            ),
        ),
        (
            "preferred_locations",
            ("preferred location", "where do you want to work", "cities", "locations"),
        ),
        ("current_company", ("current company", "company do you work", "employer")),
        (
            "current_role",
            (
                "current role",
                "current position",
                "role are you currently",
                "working as",
                "job title",
            ),
        ),
        (
            "experience_years",
            ("years of experience", "professional experience", "total experience"),
        ),
        ("skills", ("skills", "technologies", "tools", "frameworks")),
        (
            "preferred_roles",
            ("role would you", "role are you looking", "move into next", "target role"),
        ),
        ("remote_preference", ("remote", "hybrid", "on-site", "onsite")),
        ("expected_salary", ("salary", "compensation")),
        ("education", ("education", "degree", "university", "college")),
        ("certifications", ("certification", "certificate")),
        ("projects", ("project", "responsibilities")),
    )
    for topic, needles in rules:
        if any(needle in q for needle in needles):
            return topic
    return "conversation_" + hashlib.sha256(q.encode()).hexdigest()[:16]


def _authoritative_chat_topic(
    history: list[dict],
    voice_resume: dict | None = None,
) -> str | None:
    """Return the topic of the newest unanswered assistant question.

    This is intentionally resolved before any broad LLM extraction.  Persisted
    intake state is authoritative when present; the latest assistant question
    in the request is the fallback for ordinary chat.  Old ledger/missing-field
    values are planning hints and must not rebind a newer answer.
    """
    for message in reversed(history[:-1]):
        if message.get("role") != "assistant":
            continue
        question = _clean_str(message.get("content"))
        if "?" in question:
            return _stable_intake_topic(question)
    if voice_resume:
        current = _clean_str(voice_resume.get("current_question"))
        if current:
            return _stable_intake_topic(current)
    return None


def _route_authoritative_chat_answer(topic: str | None, answer: str) -> dict | None:
    """Constrain an answer that belongs to an active intake question."""
    value = _clean_str(answer).strip(" .;:")
    if not topic or not value:
        return None
    if topic == "certifications":
        # A certification is a credential even when its name contains a role
        # word (Architect, Engineer, Developer, Professional, ...).  Never
        # let generic role extraction reinterpret this answer as employment.
        return {"certifications": _split_update_list(value) or [value]}
    if topic == "willing_to_relocate":
        if re.search(
            r"\b(?:yes|yeah|yep|sure|absolutely|of course|i am|open to)\b", value, re.I
        ):
            return {"willing_to_relocate": True}
        if re.search(
            r"\b(?:no|nope|not|cannot|can't|unable|rather not)\b", value, re.I
        ):
            return {"willing_to_relocate": False}
    return None


def _certification_question(history: list[dict]) -> str | None:
    """Return the active certification question used to bind an answer."""
    for message in reversed(history[:-1]):
        if message.get("role") != "assistant":
            continue
        content = _clean_str(message.get("content"))
        if "?" in content and _stable_intake_topic(content) == "certifications":
            return content
    return None


def _certification_extraction_updates(result: ExtractionResult) -> dict | None:
    """Convert a valid extraction result to the existing persistence shape."""
    if result.status != "ok" or result.target_field != "certifications":
        return None
    value = result.value if isinstance(result.value, dict) else {}
    name = value.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    return {"certifications": [name.strip()]}


def _obvious_certification_duplicate(candidate: dict, answer: str) -> str | None:
    """Find an existing certification explicitly named in the answer."""
    answer_key = _normalize_profile_key(answer)
    if not answer_key:
        return None
    for existing in _existing_profile_list(candidate, "certifications"):
        existing_key = _normalize_profile_key(existing)
        if len(existing_key) >= 3 and existing_key in answer_key:
            return str(existing)
    return None


def _skills_question(history: list[dict]) -> str | None:
    """Return the active skills question used to bind an answer."""
    for message in reversed(history[:-1]):
        if message.get("role") != "assistant":
            continue
        content = _clean_str(message.get("content"))
        if "?" in content and _stable_intake_topic(content) == "skills":
            return content
    return None


def _skills_extraction_updates(result: ExtractionResult) -> dict | None:
    """Convert a valid skills extraction to the existing persistence shape."""
    if result.status != "ok" or result.target_field != "skills":
        return None
    if not isinstance(result.value, list):
        return None
    skills = [
        item.strip() for item in result.value if isinstance(item, str) and item.strip()
    ]
    if not skills:
        return None
    return {"skills": _merge_skills([], skills)}


def _obvious_skill_duplicate(candidate: dict, answer: str) -> str | None:
    """Find an existing skill explicitly named in the answer."""
    answer_key = _normalize_profile_key(answer)
    if not answer_key:
        return None
    for existing in _existing_profile_list(candidate, "skills"):
        existing_key = _normalize_profile_key(existing)
        if len(existing_key) >= 2 and re.search(
            rf"(?<![a-z0-9]){re.escape(existing_key)}(?![a-z0-9])",
            answer_key,
        ):
            return str(existing)
    return None


def _education_question(history: list[dict]) -> str | None:
    """Return the active education question used to bind an answer."""
    for message in reversed(history[:-1]):
        if message.get("role") != "assistant":
            continue
        content = _clean_str(message.get("content"))
        if "?" in content and _stable_intake_topic(content) == "education":
            return content
    return None


def _education_extraction_updates(result: ExtractionResult) -> dict | None:
    """Map extraction output to the existing education JSON contract."""
    if result.status != "ok" or result.target_field != "education":
        return None
    if not isinstance(result.value, list):
        return None
    records = []
    for value in result.value:
        if not isinstance(value, dict):
            continue
        degree = _normalize_profile_text(value.get("degree"))
        institution = _normalize_profile_text(value.get("institution"))
        if not degree or not institution:
            continue
        record = {"degree": degree, "institution": institution}
        specialization = _normalize_profile_text(value.get("specialization"))
        if specialization:
            # ``field_of_study`` is already supported by the education merge
            # and display compatibility code; no new schema field is needed.
            record["field_of_study"] = specialization
        end_date = _normalize_profile_text(value.get("end_date"))
        graduation_year = value.get("graduation_year")
        if not end_date and graduation_year is not None:
            end_date = str(graduation_year)
        if end_date:
            record["end_date"] = end_date
        start_date = _normalize_profile_text(value.get("start_date"))
        if start_date:
            record["start_date"] = start_date
        records.append(record)
    return {"education": records} if records else None


def _education_duplicate(candidate: dict, incoming: dict) -> dict | None:
    """Match exact normalized degree plus institution, not broad degree level."""
    degree_key = _normalize_profile_key(incoming.get("degree"))
    institution_key = _normalize_profile_key(incoming.get("institution"))
    if not degree_key or not institution_key:
        return None
    for row in candidate.get("education") or []:
        if not isinstance(row, dict):
            continue
        if (
            _normalize_profile_key(row.get("degree")) == degree_key
            and _normalize_profile_key(row.get("institution")) == institution_key
        ):
            return row
    return None


def _obvious_education_duplicate(candidate: dict, answer: str) -> str | None:
    """Detect a clearly repeated degree and institution before extraction."""
    answer_key = _normalize_profile_key(answer)
    if not answer_key:
        return None
    for row in candidate.get("education") or []:
        if not isinstance(row, dict):
            continue
        degree = _normalize_profile_key(row.get("degree"))
        institution = _normalize_profile_key(row.get("institution"))
        if (
            degree
            and institution
            and degree in answer_key
            and institution in answer_key
        ):
            return str(row.get("degree") or degree)
    return None


def _intake_answer_status(topic_id: str, answer: str) -> str:
    value = _clean_str(answer)
    if not value:
        return "ASKED"
    if topic_id == "experience_years" and not re.search(r"\b\d+(?:\.\d+)?\b", value):
        return "PARTIALLY_ANSWERED"
    if topic_id in {"skills", "projects", "education"} and len(value.split()) < 2:
        return "PARTIALLY_ANSWERED"
    return "ANSWERED"


async def _upsert_intake_ledger(
    candidate_id: str,
    topic_id: str,
    channel: str,
    question_text: str = "",
    answer_text: str = "",
    source_event_id: str | None = None,
    status: str | None = None,
    evidence_reference: str | None = None,
) -> None:
    final_status = status or _intake_answer_status(topic_id, answer_text)
    question_id = f"{topic_id}:canonical"
    async with SessionLocal() as db:
        await db.execute(
            text(
                "\n            INSERT INTO candidate_intake_ledger\n             "
                "   (candidate_id, topic_id, question_id, channel, question_tex"
                "t, answer_text,\n                 status, source_event_id, evid"
                "ence_reference, asked_at, answered_at)\n            VALUES (:ci"
                "d, :topic, :qid, :channel, NULLIF(:question, ''), NULLIF(:answ"
                "er, ''),\n                    :status, :event_id, :evidence,\n  "
                "                  CASE WHEN :question <> '' THEN now() ELSE NU"
                "LL END,\n                    CASE WHEN :answer <> '' THEN now()"
                " ELSE NULL END)\n            ON CONFLICT (candidate_id, topic_i"
                "d) DO UPDATE SET\n                channel = EXCLUDED.channel,\n "
                "               question_text = COALESCE(EXCLUDED.question_text"
                ", candidate_intake_ledger.question_text),\n                answ"
                "er_text = COALESCE(EXCLUDED.answer_text, candidate_intake_ledg"
                "er.answer_text),\n                status = CASE\n               "
                "     WHEN candidate_intake_ledger.status = 'ANSWERED' AND EXCL"
                "UDED.status <> 'INVALIDATED'\n                    THEN 'ANSWERE"
                "D' ELSE EXCLUDED.status END,\n                source_event_id ="
                " COALESCE(EXCLUDED.source_event_id, candidate_intake_ledger.so"
                "urce_event_id),\n                evidence_reference = COALESCE("
                "EXCLUDED.evidence_reference, candidate_intake_ledger.evidence_"
                "reference),\n                asked_at = COALESCE(candidate_inta"
                "ke_ledger.asked_at, EXCLUDED.asked_at),\n                answer"
                "ed_at = COALESCE(EXCLUDED.answered_at, candidate_intake_ledger"
                ".answered_at),\n                updated_at = now()\n        "
            ),
            {
                "cid": candidate_id,
                "topic": topic_id,
                "qid": question_id,
                "channel": channel,
                "question": question_text,
                "answer": answer_text,
                "status": final_status,
                "event_id": source_event_id,
                "evidence": evidence_reference,
            },
        )
        await db.commit()


async def _sync_voice_ledger(
    candidate_id: str, resume: dict, source_event_id: str | None = None
) -> None:
    for turn in resume.get("completed_turns") or []:
        question, answer = (
            _clean_str(turn.get("question")),
            _clean_str(turn.get("answer")),
        )
        if question:
            await _upsert_intake_ledger(
                candidate_id,
                _stable_intake_topic(question),
                "vapi",
                question,
                answer,
                source_event_id,
                evidence_reference="raw_data.voice_intake.completed_turns",
            )
    pending = _clean_str(resume.get("current_question") or resume.get("next_question"))
    if pending:
        await _upsert_intake_ledger(
            candidate_id,
            _stable_intake_topic(pending),
            "vapi",
            pending,
            "",
            source_event_id,
            status="ASKED",
        )


async def _sync_profile_updates_to_ledger(
    candidate_id: str, updates: dict, channel: str = "chat"
) -> None:
    for field, value in (updates or {}).items():
        topic = _PROFILE_FIELD_TOPICS.get(field)
        if not topic or value in (None, "", []):
            continue
        answer = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
        await _upsert_intake_ledger(
            candidate_id,
            topic,
            channel,
            answer_text=answer,
            status="ANSWERED",
            evidence_reference=f"candidate_profile.{field}",
        )


async def _load_intake_ledger(candidate_id: str) -> list[dict]:
    async with SessionLocal() as db:
        result = await db.execute(
            text("""
            SELECT topic_id, question_id, channel, question_text, answer_text, status
            FROM candidate_intake_ledger WHERE candidate_id = :cid ORDER BY updated_at
        """),
            {"cid": candidate_id},
        )
        return [dict(row) for row in result.mappings().fetchall()]


_INTAKE_TOPIC_QUESTIONS = {
    "name": "What name would you like employers to use?",
    "location": "Where are you currently located?",
    "bio": "How would you briefly describe your professional background?",
    "current_role": "What's your current job title and industry?",
    "experience_years": "How many years of professional experience do you have?",
    "skills": "What are your strongest professional and technical skills?",
    "work_experience": (
        "Could you share your work experience, including your roles, "
        "companies, and dates?"
    ),
    "preferred_roles": "What kinds of roles are you looking for?",
    "preferred_locations": "Which locations would you prefer to work in?",
    "remote_preference": "Do you prefer remote, hybrid, on-site, or flexible work?",
    "preferred_industries": "Which industries would you like to work in?",
    "employment_types": (
        "Are you looking for full-time, part-time, contract, or freelance work?"
    ),
    "willing_to_relocate": "Are you open to relocating for the right opportunity?",
    "open_to_opportunities": "Are you currently open to new opportunities?",
    "notice_period": "What is your notice period or when could you start?",
    "expected_salary": "What salary range are you targeting?",
    "education": "What's your highest level of education?",
    "certifications": "Do you have any professional certifications?",
    "projects": "Tell me about a project that best demonstrates your skills.",
}


async def _build_authoritative_missing_questions(
    candidate: dict, prefs_row: dict | None = None
) -> list[dict]:
    """Return unanswered profile topics from persisted profile and ledger state."""
    from profile_strength_service import get_canonical_preferences

    candidate_id = str(candidate.get("id") or candidate.get("candidate_id") or "")
    raw = _parse_raw_data(candidate.get("raw_data"))
    parsed_resume = _parse_raw_data(candidate.get("parsed_resume_json"))
    resume_text = _normalize_profile_text(
        candidate.get("resume_text") or candidate.get("parsed_resume_text") or ""
    ).lower()
    # Resume parsing and voice extraction may have useful evidence persisted
    # before the canonical candidate columns are refreshed. Treat a completed
    # voice answer/known topic as evidence when deciding what is missing, but
    # never copy conversational prose into the profile field itself.
    voice_resume = _parse_raw_data(raw.get("voice_intake"))
    evidence_topics: set[str] = set()
    # Use explicit resume section/credential markers as evidence when the LLM
    # extraction missed a structured field. This is deliberately conservative:
    # a resume existing alone never marks a topic complete.
    if re.search(
        (
            r"\b(education|academic background|university|college|bachelor|"
            r"master|b\.tech|m\.tech|ph\.d)\b"
        ),
        resume_text,
    ):
        evidence_topics.add("education")
    if re.search(r"\b(projects?|portfolio|selected work)\b", resume_text):
        evidence_topics.add("projects")
    if re.search(
        r"\b(certifications?|certified|credentials?|licenses?)\b", resume_text
    ):
        evidence_topics.add("certifications")
    if re.search(
        r"\b(skills?|technologies|technical stack|proficienc(?:y|ies))\b", resume_text
    ):
        evidence_topics.add("skills")
    for turn in voice_resume.get("completed_turns") or []:
        if _clean_str(turn.get("answer")):
            topic = _stable_intake_topic(_clean_str(turn.get("question")))
            if topic:
                evidence_topics.add(topic)

    # The structured voice_intake snapshot is not the only source of truth.
    # Older/interrupted calls can have a complete raw transcript even when the
    # LLM did not produce usable completed_turns. Reconstruct Q&A pairs from
    # persisted transcripts so answered topics are never presented as missing.
    if candidate_id:
        try:
            async with SessionLocal() as db:
                transcript_rows = await db.execute(
                    text("""
                        SELECT transcript
                        FROM candidate_voice_intakes
                        WHERE candidate_id = :cid
                          AND transcript IS NOT NULL
                          AND transcript <> ''
                        ORDER BY created_at DESC
                        LIMIT 20
                    """),
                    {"cid": candidate_id},
                )
                for transcript_row in transcript_rows.mappings().all():
                    raw_transcript = _clean_str(transcript_row.get("transcript"))
                    if not raw_transcript:
                        continue
                    transcript_turns, _ = _voice_intake_turn_pairs([], raw_transcript)
                    for turn in transcript_turns:
                        if _clean_str(turn.get("answer")):
                            topic = _stable_intake_topic(
                                _clean_str(turn.get("question"))
                            )
                            if topic:
                                evidence_topics.add(topic)
        except Exception as exc:
            logger.warning(
                "[intake-transcript] could not inspect candidate=%s: %s",
                candidate_id,
                exc,
            )
    # `known_topics` is an LLM planning hint, not candidate evidence. It can
    # contain topics the model inferred or still wants to verify, so only a
    # completed turn with a non-empty answer counts here.
    preferences = get_canonical_preferences(candidate, prefs_row)
    preferences = _classify_role_and_employment_preferences(
        preferences.get("preferred_roles"),
        preferences.get("employment_types"),
        preferences,
    )
    try:
        ledger = await _load_intake_ledger(candidate_id) if candidate_id else []
    except Exception as exc:
        logger.warning(
            "[intake-ledger] could not load candidate=%s: %s", candidate_id, exc
        )
        ledger = []
    ledger_by_topic = {item.get("topic_id"): item for item in ledger}

    def first_value(*items):
        for item in items:
            if item not in (None, "", []):
                return item
        return None

    values = {
        "name": first_value(candidate.get("name"), parsed_resume.get("name")),
        "location": first_value(
            candidate.get("location"),
            raw.get("location"),
            parsed_resume.get("location"),
        ),
        "bio": first_value(
            candidate.get("summary"),
            candidate.get("bio"),
            raw.get("bio"),
            parsed_resume.get("summary"),
            parsed_resume.get("bio"),
        ),
        "current_role": first_value(
            candidate.get("current_role"),
            candidate.get("headline"),
            parsed_resume.get("current_role"),
            parsed_resume.get("headline"),
        ),
        "experience_years": first_value(
            candidate.get("experience_years"),
            candidate.get("total_experience_years"),
            parsed_resume.get("experience_years"),
            parsed_resume.get("total_experience_years"),
        ),
        "skills": first_value(candidate.get("skills"), parsed_resume.get("skills")),
        "work_experience": first_value(
            candidate.get("work_experience"), parsed_resume.get("work_experience")
        ),
        "preferred_roles": preferences.get("preferred_roles")
        or raw.get("preferred_roles"),
        "preferred_locations": preferences.get("preferred_locations")
        or raw.get("location_preferences"),
        "remote_preference": preferences.get("remote_preference")
        or raw.get("work_type_preference"),
        "preferred_industries": preferences.get("preferred_industries")
        or raw.get("preferred_industries")
        or raw.get("target_industries"),
        "employment_types": preferences.get("employment_types")
        or raw.get("employment_types"),
        "willing_to_relocate": preferences.get("willing_to_relocate")
        if preferences.get("willing_to_relocate") is not None
        else raw.get("willing_to_relocate"),
        "open_to_opportunities": preferences.get("open_to_opportunities")
        if preferences.get("open_to_opportunities") is not None
        else raw.get("open_to_opportunities"),
        "notice_period": preferences.get("notice_period")
        or raw.get("notice_period")
        or raw.get("availability"),
        "expected_salary": preferences.get("expected_salary")
        or raw.get("salary_expectation"),
        "education": first_value(
            candidate.get("education"), parsed_resume.get("education")
        ),
        "certifications": first_value(
            raw.get("certifications"),
            candidate.get("candidate_certificates"),
            candidate.get("certifications"),
            parsed_resume.get("certifications"),
        ),
        "projects": first_value(raw.get("projects"), parsed_resume.get("projects")),
    }

    questions: list[dict] = []
    for topic in INTAKE_TOPIC_PRIORITY:
        if topic == "current_company":
            continue
        saved = values.get(topic)
        ledger_item = ledger_by_topic.get(topic) or {}
        status = ledger_item.get("status")
        # An ANSWERED topic is complete.  ASKED means the question was shown
        # but the candidate has not supplied a usable answer yet, so it must
        # remain available as the next missing detail.
        if status == "ANSWERED":
            continue
        if (
            saved not in (None, "", [])
            or status == "ANSWERED"
            or topic in evidence_topics
        ):
            continue
        question = _INTAKE_TOPIC_QUESTIONS.get(topic)
        if not question:
            continue
        questions.append(
            {
                "topic_id": topic,
                "question": question,
                "status": status or "NOT_ASKED",
            }
        )
    return questions


def _voice_intake_resume_to_voice_notes(
    resume: dict,
    candidate_answer: str = "",
) -> list[dict]:
    """Reconstruct voice notes from persisted resume data and an optional answer."""
    notes: list[dict] = []
    for turn in resume.get("completed_turns") or []:
        question = _clean_str(turn.get("question"))
        answer = _clean_str(turn.get("answer"))
        if not question:
            continue
        notes.append({"role": "assistant", "text": question, "final": True})
        if answer:
            notes.append({"role": "user", "text": answer, "final": True})

    current_question = _clean_str(resume.get("current_question"))
    candidate_answer = _clean_str(candidate_answer)
    if current_question and candidate_answer:
        notes.append({"role": "assistant", "text": current_question, "final": True})
        notes.append({"role": "user", "text": candidate_answer, "final": True})
    return notes


async def _advance_voice_intake_from_chat(
    candidate_id: str,
    candidate_message: str,
    session_id: str | None = None,
) -> dict | None:
    """
    Advance persisted Voice Intake state when a chat message answers the
    active question.

    This reuses the same voice-intake parsing and resume builder as the VAPI flow.
    """
    candidate = await _get_candidate_row(candidate_id)
    raw_data = _parse_raw_data(candidate.get("raw_data"))
    existing_resume = _parse_raw_data(raw_data.get("voice_intake"))
    if not existing_resume:
        return None

    current_question = _clean_str(existing_resume.get("current_question"))
    if not current_question:
        if str(existing_resume.get("status") or "").lower() == "completed":
            return None
        if not existing_resume.get("has_open_question"):
            updated_resume = _build_voice_intake_resume_from_notes(
                [],
                "",
                existing_resume,
                candidate_profile=candidate,
            )
            if updated_resume != existing_resume:
                await _save_voice_intake_resume(candidate_id, updated_resume)
                return updated_resume
        return None

    completed_turns = existing_resume.get("completed_turns") or []
    if any(
        _clean_str(turn.get("question")) == current_question for turn in completed_turns
    ):
        return None

    candidate_answer = _clean_str(candidate_message)
    if not candidate_answer:
        return None

    latest_completed_answer = _clean_str(existing_resume.get("latest_completed_answer"))
    latest_completed_question = _clean_str(
        existing_resume.get("latest_completed_question")
    )
    if (
        latest_completed_answer
        and candidate_answer == latest_completed_answer
        and latest_completed_question
        and latest_completed_question != current_question
    ):
        return None

    if _is_brief_user_acknowledgement(candidate_answer):
        return None
    if _is_clarification_request(candidate_answer):
        return None
    if _candidate_fragment_is_off_topic(current_question, candidate_answer):
        return None

    merged_turns = [dict(t) for t in completed_turns if _clean_str(t.get("question"))]
    if any(
        _clean_str(turn.get("question")) == current_question
        and _clean_str(turn.get("answer")) == candidate_answer
        for turn in merged_turns
    ):
        return None
    merged_turns.append({"question": current_question, "answer": candidate_answer})

    staged_resume = dict(existing_resume)
    staged_resume["completed_turns"] = merged_turns
    staged_resume["current_question"] = current_question
    staged_resume["progress"] = len(merged_turns)
    staged_resume["status"] = str(
        existing_resume.get("status") or "in_progress"
    ).lower()

    llm_analysis = await _llm_analyze_intake(
        candidate,
        merged_turns,
        None,
        endpoint="/api/chat",
        session_id=session_id,
    )
    if not llm_analysis or not llm_analysis.get("current_question_answered"):
        return None

    updated_resume = _build_voice_intake_resume_from_notes(
        [],
        "",
        staged_resume,
        candidate_profile=candidate,
        llm_analysis=llm_analysis,
    )

    if updated_resume == existing_resume:
        return None

    await _save_voice_intake_resume(candidate_id, updated_resume)
    return updated_resume


async def _get_candidate_row(candidate_id: str) -> dict:
    return await _profile_get_candidate_row(
        candidate_id, _profile_persistence_dependencies()
    )


async def _get_candidate_row_for_update(db: Any, candidate_id: str) -> dict:
    return await _profile_get_candidate_row_for_update(
        db, candidate_id, _profile_persistence_dependencies()
    )






# ---------- Semantic matching helper ----------


async def _trigger_matching(candidate_id: str) -> bool | None:
    """Fire-and-forget: refresh semantic job matches for a candidate."""
    try:
        from candidate_job_matching_service import refresh_candidate_job_matches

        candidate = await _get_candidate_row(candidate_id)
        # candidate_preferences is the authoritative persisted source for
        # career intent. Attach it to the matching profile without changing
        # the retrieval or recommendation persistence flow.
        async with SessionLocal() as db:
            prefs_result = await db.execute(
                text(
                    "SELECT * FROM candidate_preferences WHERE candidate_id"
                    " = :cid LIMIT "
                    "1"
                ),
                {"cid": candidate_id},
            )
            prefs_row = prefs_result.mappings().fetchone()
        candidate["_prefs_row"] = dict(prefs_row) if prefs_row else None
        refreshed = await refresh_candidate_job_matches(
            candidate_id, candidate, SessionLocal
        )
        if refreshed:
            await _complete_recommendation_refresh_retry(
                candidate_id,
                int(candidate.get("matching_profile_revision") or 0),
                "00000000-0000-0000-0000-000000000000",
            )
        elif candidate.get("_refresh_lease_contention"):
            return None
        else:
            await _schedule_recommendation_refresh_retry(
                candidate_id,
                int(candidate.get("matching_profile_revision") or 0),
                "refresh_not_completed",
                immediate=False,
            )
        return bool(refreshed)
    except Exception as e:
        logger.warning("[matching] Failed for candidate %s: %s", candidate_id, e)
        try:
            candidate = await _get_candidate_row(candidate_id)
            await _schedule_recommendation_refresh_retry(
                candidate_id,
                int(candidate.get("matching_profile_revision") or 0),
                type(e).__name__,
                immediate=False,
            )
        except Exception:
            logger.exception("[matching-retry] Could not persist failed refresh state")
        return False


def _voice_intake_completed_for_matching(candidate: dict) -> bool:
    """Require usable persisted profile data, not completed workflow status."""
    from candidate_job_matching_service import candidate_ready_for_matching

    ready, reason = candidate_ready_for_matching(candidate)
    logger.info("[matching] API readiness=%s reason=%s", ready, reason)
    return ready


def _schedule_voice_intake_matching(candidate_id: str, status: str) -> None:
    """Schedule matching only after the voice-intake workflow is complete."""
    if status == "completed":
        asyncio.ensure_future(_trigger_matching(candidate_id))


# ---------- Routes ----------


@api_router.get("/")
async def root():
    return {"message": "Pontis / Eve API is running"}


async def upload_profile_photo(
    candidate_id: str,
    file: UploadFile = File(...),  # noqa: B008
    authorization: str | None = Header(default=None),
):
    _configure_storage_route_dependencies()
    return await _storage_upload_profile_photo(candidate_id, file, authorization)


async def view_profile_photo(
    candidate_id: str,
    authorization: str | None = Header(default=None),
):
    _configure_storage_route_dependencies()
    return await _storage_view_profile_photo(candidate_id, authorization)


async def delete_profile_photo(
    candidate_id: str,
    authorization: str | None = Header(default=None),
):
    _configure_storage_route_dependencies()
    return await _storage_delete_profile_photo(candidate_id, authorization)


@api_router.delete("/candidate/{candidate_id}/account")
async def delete_candidate_account(
    candidate_id: str,
    authorization: str | None = Header(default=None),
):
    _verify_candidate_session_token(_get_bearer_token(authorization), candidate_id)
    candidate = await _get_candidate_row(candidate_id)
    candidate_dir = _candidate_storage_dir(candidate_id)
    raw_data = _parse_raw_data(candidate.get("raw_data"))

    file_paths: set[str] = set()
    photo_path = raw_data.get("photo_file_path")
    if isinstance(photo_path, str) and photo_path.strip():
        file_paths.add(photo_path.strip())

    delete_tables = [
        "candidate_chat_sessions",
        "eve_outbound_events",
        "recruiter_interest_requests",
        "candidate_activity_feed",
        "candidate_job_recommendations",
        "candidate_voice_intakes",
        "candidate_voice_sessions",
        "candidate_certificates",
        "candidate_preferences",
        "candidate_feedback",
        "candidate_lifecycle_events",
        "email_communications",
        "inbound_email_replies",
        "internal_candidate_resumes",
        "interview_evaluations",
        "interview_sessions",
        "interviews",
        "ats_exports",
        "automation_jobs",
        "booking_links",
        "linkedin_attachments",
        "linkedin_connections",
        "linkedin_conversations",
        "linkedin_jobs",
        "linkedin_messages",
        "notification_events",
        "notification_workflow_tokens",
        "outreach_events",
        "ranking_explanations",
        "recruiter_notes",
        "recruiter_tasks",
    ]

    async with SessionLocal() as db:
        cert_rows = await db.execute(
            text(
                "SELECT file_path FROM candidate_certificates WHERE candidate_id = :cid"
            ),
            {"cid": candidate_id},
        )
        file_paths.update(str(row[0]).strip() for row in cert_rows.fetchall() if row[0])

        resume_rows = await db.execute(
            text(
                "SELECT source_path FROM internal_candidate_resumes WHERE "
                "candidate_id = :cid"
            ),
            {"cid": candidate_id},
        )
        file_paths.update(
            str(row[0]).strip() for row in resume_rows.fetchall() if row[0]
        )

        for table in delete_tables:
            await db.execute(
                text(f"DELETE FROM {table} WHERE candidate_id = :cid"),
                {"cid": candidate_id},
            )

        await db.execute(
            text("DELETE FROM candidates WHERE id = :cid"), {"cid": candidate_id}
        )
        await db.commit()

    await profile_cache.invalidate(candidate_id)

    for path_str in sorted(file_paths):
        try:
            resolved = Path(path_str).resolve()
            if candidate_dir in resolved.parents or resolved == candidate_dir:
                resolved.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning(
                "[account-delete] could not delete file %s: %s", path_str, exc
            )

    try:
        if candidate_dir.exists():
            shutil.rmtree(candidate_dir)
    except Exception as exc:
        logger.warning(
            "[account-delete] could not remove storage dir %s: %s", candidate_dir, exc
        )

    return {"status": "deleted", "candidate_id": candidate_id}


@api_router.post("/candidate/{candidate_id}/help")
async def candidate_help(
    candidate_id: str,
    body: CandidateHelpRequest,
    authorization: str | None = Header(default=None),
):
    _verify_candidate_session_token(_get_bearer_token(authorization), candidate_id)
    candidate = await _get_candidate_row(candidate_id)

    subject = body.subject.strip()
    message = body.message.strip()
    if len(subject) < 3:
        raise HTTPException(status_code=400, detail="Subject is required.")
    if len(message) < 5:
        raise HTTPException(status_code=400, detail="Message is required.")
    if len(subject) > 180:
        raise HTTPException(status_code=400, detail="Subject is too long.")
    if len(message) > 5000:
        raise HTTPException(status_code=400, detail="Message is too long.")

    await _send_support_email(
        subject=subject,
        message=message,
        candidate_email=str(candidate.get("email") or ""),
    )
    return {"status": "sent"}


async def get_candidate_profile(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    return await _profile_get_candidate_profile_payload(
        candidate_id, _profile_persistence_dependencies()
    )


@api_router.put("/candidate/{candidate_id}/job-search-status")
async def update_job_search_status(
    candidate_id: str,
    body: JobSearchStatusRequest,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        await db.execute(
            text(
                """
                INSERT INTO candidate_preferences
                    (id, candidate_id, job_search_status, created_at, updated_at)
                VALUES
                    (:id, :cid, :status, now(), now())
                ON CONFLICT (candidate_id) DO UPDATE SET
                    job_search_status = EXCLUDED.job_search_status,
                    updated_at = now()
                """
            ),
            {"id": str(uuid.uuid4()), "cid": candidate_id, "status": body.status},
        )
        await db.commit()
    await profile_cache.invalidate(candidate_id)
    return {
        "success": True,
        "candidate_id": candidate_id,
        "job_search_status": body.status,
    }


async def update_candidate_profile(
    candidate_id: str,
    body: ManualProfileUpdateRequest,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    return await _profile_update_profile(candidate_id, body, _profile_update_dependencies())
async def get_candidate_profile_strength(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    return await _profile_get_profile_strength(
        candidate_id, _profile_strength_dependencies()
    )
async def download_candidate_profile(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    profile = await _get_candidate_profile_payload(candidate_id)
    candidate_row = await _get_candidate_row(candidate_id)
    profile["raw_data"] = _parse_raw_data(candidate_row.get("raw_data"))
    candidate_name = _pdf_safe_text(profile.get("name")) or f"candidate_{candidate_id}"
    filename = _pdf_filename(candidate_name, candidate_id)
    return Response(
        content=_build_candidate_profile_pdf(profile),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
async def get_candidate_documents(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _configure_storage_route_dependencies()
    return await _storage_get_candidate_documents(candidate_id, authorization)


async def view_resume(
    candidate_id: str,
    download: bool = False,
    authorization: str | None = Header(default=None),
    candidate_token: str | None = Form(default=None),
):
    _configure_storage_route_dependencies()
    return await _storage_view_resume(
        candidate_id, download, authorization, candidate_token
    )


async def view_application_resume(
    candidate_id: str,
    resume_id: str,
    download: bool = False,
    authorization: str | None = Header(default=None),
    candidate_token: str | None = Form(default=None),
):
    _configure_storage_route_dependencies()
    return await _storage_view_application_resume(
        candidate_id, resume_id, download, authorization, candidate_token
    )


@api_router.post("/candidate/{candidate_id}/certificates/upload")
async def upload_certificate(
    candidate_id: str,
    file: UploadFile = File(...),  # noqa: B008
    authorization: str | None = Header(default=None),
):
    _verify_candidate_session_token(_get_bearer_token(authorization), candidate_id)
    await _get_candidate_row(candidate_id)
    if not any(
        (file.filename or "").lower().endswith(ext)
        for ext in CERTIFICATE_EXTENSIONS
    ):
        raise HTTPException(status_code=400, detail="Unsupported file type.")

    file_bytes = await file.read()
    dest_path = store_certificate_file(
        DOCS_DIR, candidate_id, file.filename or "cert", file_bytes
    )

    cert_id = str(uuid.uuid4())
    async with SessionLocal() as db:
        await db.execute(
            text(
                "INSERT INTO candidate_certificates (id, candidate_id, file_name, "
                "file_path, created_at) VALUES (:id, :cid, :fn, :fp, now())"
            ),
            {
                "id": cert_id,
                "cid": candidate_id,
                "fn": file.filename,
                "fp": dest_path.name,
            },
        )
        await db.commit()
    return {"id": cert_id, "filename": file.filename}


@api_router.get("/candidate/{candidate_id}/certificates/{cert_id}/view")
@api_router.post("/candidate/{candidate_id}/certificates/{cert_id}/view")
async def view_certificate(
    candidate_id: str,
    cert_id: str,
    download: bool = False,
    authorization: str | None = Header(default=None),
    candidate_token: str | None = Form(default=None),
):
    _verify_document_view_session(candidate_id, authorization, candidate_token)
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT file_name, file_path FROM candidate_certificates WHERE id = "
                ":cid AND candidate_id = :owner LIMIT 1"
            ),
            {"cid": cert_id, "owner": candidate_id},
        )
        result = row.fetchone()
    if not result:
        raise HTTPException(status_code=404, detail="Certificate not found.")
    filename, file_path = result[0], result[1]
    path = _resolve_candidate_document_path(candidate_id, "certificates", file_path)
    if not path or not path.exists():
        raise HTTPException(status_code=404, detail="Certificate file not available.")
    disposition = "attachment" if download else "inline"
    return FileResponse(
        str(path),
        media_type=_document_media_type(path),
        filename=filename,
        headers={"Content-Disposition": f'{disposition}; filename="{filename}"'},
    )


@api_router.delete("/candidate/{candidate_id}/certificates/{cert_id}")
async def delete_certificate(
    candidate_id: str, cert_id: str, authorization: str | None = Header(default=None)
):
    _verify_candidate_session_token(_get_bearer_token(authorization), candidate_id)
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT file_path FROM candidate_certificates WHERE id = :cid AND "
                "candidate_id = :owner LIMIT 1"
            ),
            {"cid": cert_id, "owner": candidate_id},
        )
        result = row.fetchone()
    if not result:
        raise HTTPException(status_code=404, detail="Certificate not found.")
    file_path = result[0]
    async with SessionLocal() as db:
        await db.execute(
            text(
                "DELETE FROM candidate_certificates WHERE id = :cid AND candidate_id "
                "= :owner"
            ),
            {"cid": cert_id, "owner": candidate_id},
        )
        await db.commit()
    stored_file_path = _resolve_candidate_document_path(
        candidate_id, "certificates", file_path
    )
    if stored_file_path:
        try:
            stored_file_path.unlink(missing_ok=True)
        except Exception as e:
            logger.warning("Could not delete certificate file %s: %s", file_path, e)
    return {"status": "deleted"}


@api_router.post("/candidate/{candidate_id}/certificates/{cert_id}/replace")
async def replace_certificate(
    candidate_id: str,
    cert_id: str,
    file: UploadFile = File(...),  # noqa: B008
    authorization: str | None = Header(default=None),
):
    _verify_candidate_session_token(_get_bearer_token(authorization), candidate_id)
    await _get_candidate_row(candidate_id)
    if not any(
        (file.filename or "").lower().endswith(ext)
        for ext in CERTIFICATE_EXTENSIONS
    ):
        raise HTTPException(status_code=400, detail="Unsupported file type.")

    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT file_path FROM candidate_certificates WHERE id = :cid AND "
                "candidate_id = :owner LIMIT 1"
            ),
            {"cid": cert_id, "owner": candidate_id},
        )
        result = row.fetchone()
    if not result:
        raise HTTPException(status_code=404, detail="Certificate not found.")

    old_path = _resolve_candidate_document_path(candidate_id, "certificates", result[0])
    if old_path and old_path.exists():
        old_path.unlink(missing_ok=True)

    file_bytes = await file.read()
    dest_path = store_certificate_file(
        DOCS_DIR, candidate_id, file.filename or "cert", file_bytes
    )

    async with SessionLocal() as db:
        await db.execute(
            text(
                "UPDATE candidate_certificates SET file_name=:fn, file_path=:fp WHERE "
                "id=:cid AND candidate_id=:owner"
            ),
            {
                "fn": file.filename,
                "fp": dest_path.name,
                "cid": cert_id,
                "owner": candidate_id,
            },
        )
        await db.commit()
    return {"id": cert_id, "filename": file.filename}




# ---------- Voice intake models ----------


# ---------- Voice intake migration (idempotent) ----------

CREATE_VOICE_INTAKES_TABLE = """
CREATE TABLE IF NOT EXISTS candidate_voice_intakes (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    candidate_id    UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    transcript      TEXT NOT NULL,
    voice_notes     JSONB,
    status          TEXT NOT NULL DEFAULT 'pending',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at    TIMESTAMPTZ
)
"""

CREATE_VOICE_INTAKES_INDEX = """
CREATE INDEX IF NOT EXISTS idx_cvi_candidate ON candidate_voice_intakes(candidate_id)
"""

# Stable, cross-channel state.  A row is the latest state for one semantic
# profile topic; wording and channel may change without creating a new topic.
CREATE_CANDIDATE_INTAKE_LEDGER = """
CREATE TABLE IF NOT EXISTS candidate_intake_ledger (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    candidate_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    topic_id TEXT NOT NULL,
    question_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('vapi', 'chat', 'system')),
    question_text TEXT,
    answer_text TEXT,
    status TEXT NOT NULL CHECK (status IN
        ('NOT_ASKED','ASKED','ANSWERED','PARTIALLY_ANSWERED','SKIPPED','INVALIDATED')),
    source_event_id TEXT,
    evidence_reference TEXT,
    asked_at TIMESTAMPTZ,
    answered_at TIMESTAMPTZ,
    supersedes UUID REFERENCES candidate_intake_ledger(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (candidate_id, topic_id)
)
"""
CREATE_CANDIDATE_INTAKE_LEDGER_EVENT_INDEX = """
CREATE INDEX IF NOT EXISTS idx_cil_source_event
ON candidate_intake_ledger(candidate_id, source_event_id)
WHERE source_event_id IS NOT NULL
"""
CREATE_VAPI_EVENTS_TABLE = """
CREATE TABLE IF NOT EXISTS candidate_voice_provider_events (
    provider_event_id TEXT PRIMARY KEY,
    candidate_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    vapi_call_id TEXT,
    transcript_hash TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'processing',
    processed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""
CREATE_VAPI_EVENTS_CALL_INDEX = """
CREATE INDEX IF NOT EXISTS idx_cvpe_candidate_call
ON candidate_voice_provider_events(candidate_id, vapi_call_id)
"""

ALTER_CANDIDATE_JOB_RECS_ADD_REASON = """
ALTER TABLE candidate_job_recommendations
ADD COLUMN IF NOT EXISTS hidden_reason TEXT
"""

CREATE_DAILY_JOB_ACCESS_TABLE = (
    "\nCREATE TABLE IF NOT EXISTS candidate_daily_job_access (\n    c"
    "andidate_id       UUID NOT NULL REFERENCES candidates(id) ON D"
    "ELETE CASCADE,\n    recommendation_id  UUID NOT NULL REFERENCES"
    " candidate_job_recommendations(id) ON DELETE CASCADE,\n    acce"
    "ss_date        DATE NOT NULL,\n    accessed_at        TIMESTAMP"
    "TZ NOT NULL DEFAULT now(),\n    PRIMARY KEY (candidate_id, reco"
    "mmendation_id, access_date)\n)\n"
)

CREATE_DAILY_JOB_ACCESS_INDEX = """
CREATE INDEX IF NOT EXISTS idx_cdja_candidate_date
ON candidate_daily_job_access (candidate_id, access_date)
"""

FREE_DAILY_RESUME_FIX_CREDITS = 10
INITIAL_RESUME_FIX_CREDITS = 100
RESUME_FIX_CREDIT_COST = 3

CREATE_RESUME_FIX_CREDITS_TABLE = (
    "\nCREATE TABLE IF NOT EXISTS candidate_resume_fix_credit_claims"
    " (\n    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),\n    cand"
    "idate_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CAS"
    "CADE,\n    usage_date DATE NOT NULL,\n    credit_source TEXT NOT"
    " NULL DEFAULT 'daily',\n    created_at TIMESTAMPTZ NOT NULL DEF"
    "AULT now(),\n    consumed_at TIMESTAMPTZ\n)\n"
)

CREATE_RESUME_FIX_CREDIT_BALANCES_TABLE = """
CREATE TABLE IF NOT EXISTS candidate_resume_fix_credit_balances (
    candidate_id UUID PRIMARY KEY REFERENCES candidates(id) ON DELETE CASCADE,
    starter_credits_remaining INTEGER NOT NULL DEFAULT 100,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (starter_credits_remaining >= 0)
)
"""

ALTER_RESUME_FIX_CREDITS_ADD_CONSUMED_AT = (
    "\nALTER TABLE candidate_resume_fix_credit_claims\nADD COLUMN IF "
    "NOT EXISTS consumed_at TIMESTAMPTZ\n"
)

ALTER_RESUME_FIX_CREDITS_ADD_SOURCE = """
ALTER TABLE candidate_resume_fix_credit_claims
ADD COLUMN IF NOT EXISTS credit_source TEXT NOT NULL DEFAULT 'daily'
"""

CREATE_RESUME_FIX_ENTITLEMENTS_TABLE = (
    "\nCREATE TABLE IF NOT EXISTS candidate_resume_fix_entitlements "
    "(\n    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),\n    candi"
    "date_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASC"
    "ADE,\n    job_id UUID NOT NULL REFERENCES job_descriptions(id) "
    "ON DELETE CASCADE,\n    recommendation_id UUID REFERENCES candi"
    "date_job_recommendations(id) ON DELETE SET NULL,\n    first_cla"
    "im_id UUID REFERENCES candidate_resume_fix_credit_claims(id) O"
    "N DELETE SET NULL,\n    created_at TIMESTAMPTZ NOT NULL DEFAULT"
    " now(),\n    UNIQUE (candidate_id, job_id)\n)\n"
)

ALTER_RESUME_FIX_CLAIMS_ADD_ENTITLEMENT = (
    "\nALTER TABLE candidate_resume_fix_credit_claims\nADD COLUMN"
    " IF NOT EXISTS entitlement_id UUID REFERENCES candidate_re"
    "sume_fix_entitlements(id) ON DELETE SET NULL\n"
)

ALTER_RESUME_FIX_CLAIMS_ADD_KIND = """
ALTER TABLE candidate_resume_fix_credit_claims
ADD COLUMN IF NOT EXISTS claim_kind TEXT NOT NULL DEFAULT 'charged'
"""

ALTER_RESUME_FIX_CLAIMS_ADD_COST = """
ALTER TABLE candidate_resume_fix_credit_claims
ADD COLUMN IF NOT EXISTS credit_cost INTEGER NOT NULL DEFAULT 3
"""

CREATE_RESUME_FIX_CREDITS_INDEX = """
CREATE INDEX IF NOT EXISTS idx_crfcc_candidate_date
ON candidate_resume_fix_credit_claims (candidate_id, usage_date)
"""

CREATE_APPLICATION_RESUMES_TABLE = (
    "\nCREATE TABLE IF NOT EXISTS candidate_application_resumes (\n  "
    "  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),\n    candidate"
    "_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,"
    "\n    recommendation_id UUID NOT NULL REFERENCES candidate_job_"
    "recommendations(id) ON DELETE CASCADE,\n    job_id UUID REFEREN"
    "CES job_descriptions(id) ON DELETE SET NULL,\n    company_name "
    "TEXT NOT NULL,\n    file_name TEXT NOT NULL,\n    file_path TEXT"
    " NOT NULL,\n    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),\n"
    "    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),\n    UNIQUE "
    "(candidate_id, recommendation_id)\n)\n"
)

CREATE_APPLICATION_RESUMES_INDEX = (
    "\nCREATE INDEX IF NOT EXISTS idx_car_candidate ON candidate_app"
    "lication_resumes (candidate_id, created_at DESC)\n"
)


async def _ensure_voice_intake_table():
    async with SessionLocal() as db:
        await db.execute(text(CREATE_VOICE_INTAKES_TABLE))
        await db.execute(text(CREATE_VOICE_INTAKES_INDEX))
        await db.execute(text(CREATE_CANDIDATE_INTAKE_LEDGER))
        await db.execute(text(CREATE_CANDIDATE_INTAKE_LEDGER_EVENT_INDEX))
        await db.execute(text(CREATE_VAPI_EVENTS_TABLE))
        await db.execute(text(CREATE_VAPI_EVENTS_CALL_INDEX))
        await db.commit()


async def _ensure_schema():
    async with SessionLocal() as db:
        await db.execute(text(CREATE_VOICE_INTAKES_TABLE))
        await db.execute(text(CREATE_VOICE_INTAKES_INDEX))
        await db.execute(text(CREATE_CANDIDATE_INTAKE_LEDGER))
        await db.execute(text(CREATE_CANDIDATE_INTAKE_LEDGER_EVENT_INDEX))
        await db.execute(text(CREATE_VAPI_EVENTS_TABLE))
        await db.execute(text(CREATE_VAPI_EVENTS_CALL_INDEX))
        await db.execute(text(ALTER_CANDIDATE_JOB_RECS_ADD_REASON))
        await db.execute(text(CREATE_DAILY_JOB_ACCESS_TABLE))
        await db.execute(text(CREATE_DAILY_JOB_ACCESS_INDEX))
        await db.execute(text(CREATE_RESUME_FIX_CREDITS_TABLE))
        await db.execute(text(CREATE_RESUME_FIX_CREDIT_BALANCES_TABLE))
        await db.execute(text(ALTER_RESUME_FIX_CREDITS_ADD_CONSUMED_AT))
        await db.execute(text(ALTER_RESUME_FIX_CREDITS_ADD_SOURCE))
        await db.execute(text(CREATE_RESUME_FIX_ENTITLEMENTS_TABLE))
        await db.execute(text(ALTER_RESUME_FIX_CLAIMS_ADD_ENTITLEMENT))
        await db.execute(text(ALTER_RESUME_FIX_CLAIMS_ADD_KIND))
        await db.execute(text(ALTER_RESUME_FIX_CLAIMS_ADD_COST))
        await db.execute(text(CREATE_RESUME_FIX_CREDITS_INDEX))
        await db.execute(text(CREATE_APPLICATION_RESUMES_TABLE))
        await db.execute(text(CREATE_APPLICATION_RESUMES_INDEX))
        await db.execute(text(CREATE_CHAT_SESSIONS_TABLE))
        await db.execute(text(CREATE_CHAT_SESSIONS_IDX))
        await db.commit()


@app.on_event("startup")
async def on_startup():
    global _retry_worker_task

    _validated_candidate_session_secret()
    if LOCAL_TESTING_MODE:
        logger.info(
            "Local testing mode enabled; skipping schema initialization, retry worker, "
            "and job-ingestion scheduler"
        )
        return

    await _ensure_schema()
    _retry_worker_task = asyncio.create_task(_retry_worker())
    from app.job_ingestion.scheduler import start_scheduler

    start_scheduler()


@app.on_event("shutdown")
async def on_shutdown():
    global _retry_worker_task

    from app.job_ingestion.scheduler import stop_scheduler

    stop_scheduler()
    if _retry_worker_task is not None:
        _retry_worker_task.cancel()
        with suppress(asyncio.CancelledError):
            await _retry_worker_task
        _retry_worker_task = None


def _updated_resume_pdf_path(candidate_id: str) -> Path:
    """Return the candidate-owned path for the Resume Editor PDF artifact."""
    return (_candidate_storage_dir(candidate_id) / "updated_resume.pdf").resolve()


def _is_candidate_resume_path(candidate_id: str, path: Path | None) -> bool:
    """Accept only a generated resume artifact inside this candidate's volume."""
    if not path:
        return False
    try:
        path.resolve().relative_to(
            (_candidate_storage_dir(candidate_id) / "resume").resolve()
        )
        return True
    except ValueError:
        # Backward compatibility for the former fixed Resume Editor artifact.
        return path.resolve() == _updated_resume_pdf_path(candidate_id)


def _application_resume_filename(company_name: str, candidate_name: str) -> str:
    """Human-readable, filesystem-safe name for a company-specific resume."""

    def part(value: str) -> str:
        value = re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")
        return value or "unknown"

    return f"{part(company_name)}_{part(candidate_name)}.pdf"


def _application_resume_storage_key(recommendation_id: str, filename: str) -> str:
    """Return the DB value, relative to the candidate document root."""
    return f"application_resumes/{recommendation_id}/{filename}"


def _resolve_application_resume_storage_key(
    candidate_id: str, storage_key: Any
) -> Path | None:
    """Resolve a canonical, slash-delimited relative application-resume key."""
    if not isinstance(storage_key, str) or not storage_key.strip():
        return None
    if storage_key.startswith(("/", "\\")) or re.match(
        r"^[A-Za-z]:[\\\\/]", storage_key
    ):
        return None
    # Path() treats a Windows separator as a normal character on Linux, so
    # normalize both styles before applying the candidate-volume boundary.
    parts = [part for part in re.split(r"[\\\\/]+", storage_key.strip()) if part]
    if not parts or any(part in {".", ".."} for part in parts):
        return None
    # New rows store a candidate-relative canonical key.  Old rows were
    # relative directly to the application-resume volume; retain that read
    # compatibility without permitting a path outside the candidate volume.
    if parts[0] == "application_resumes":
        parts = parts[1:]
    if not parts:
        return None
    root = (_candidate_storage_dir(candidate_id) / "application_resumes").resolve()
    path = (root.joinpath(*parts)).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    return path


def _resolve_application_resume_path(
    candidate_id: str,
    storage_key: Any,
    *,
    recommendation_id: str | None = None,
    resume_id: str | None = None,
    filename: str | None = None,
    recover_legacy: bool = False,
    diagnostics: dict[str, Any] | None = None,
) -> Path | None:
    """Resolve the one candidate/job-specific application-resume location.

    New rows use ``<recommendation id>/<display filename>``.  That makes the
    DB reference portable and prevents two applications with equal display
    filenames from sharing a file.  Legacy deployments used ``<rec>.pdf`` or
    stale absolute paths, so View can recover only those candidate-owned,
    deterministic alternatives.
    """
    root = (_candidate_storage_dir(candidate_id) / "application_resumes").resolve()
    canonical_relative_path = (
        _application_resume_storage_key(recommendation_id, filename)
        if recommendation_id and filename
        else None
    )
    if diagnostics is not None:
        diagnostics.update(
            {
                "persistent_root": str(root),
                "canonical_relative_path": canonical_relative_path,
                "legacy_fallbacks": [],
            }
        )
    path = _resolve_application_resume_storage_key(candidate_id, storage_key)
    # Old rows may contain a mounted-volume absolute path. Their basename is
    # still a useful legacy key, but never an authority outside DOCS_DIR.
    if not path:
        path = _resolve_candidate_document_path(
            candidate_id, "application_resumes", storage_key
        )
    if path and path.exists():
        if diagnostics is not None:
            diagnostics["selected_path"] = str(path)
        return path
    if not recover_legacy:
        return path

    keys = []
    if recommendation_id and filename:
        keys.append(_application_resume_storage_key(recommendation_id, filename))
    if recommendation_id:
        keys.append(f"{recommendation_id}.pdf")  # pre-canonical storage
    if resume_id and filename:
        keys.append(_application_resume_storage_key(resume_id, filename))
    if resume_id:
        keys.append(f"{resume_id}.pdf")
    for key in keys:
        recovered = _resolve_application_resume_storage_key(candidate_id, key)
        if diagnostics is not None:
            diagnostics["legacy_fallbacks"].append(
                str(recovered) if recovered else f"invalid:{key}"
            )
        if recovered and recovered.exists() and recovered.is_file():
            if diagnostics is not None:
                diagnostics["selected_path"] = str(recovered)
            return recovered

    # Do not search by filename.  Even a unique current match could belong to
    # a different recommendation after data cleanup or a prior generic-name
    # bug.  Recovery must remain constrained to explicit recommendation or
    # application-resume IDs above.
    if diagnostics is not None:
        diagnostics["selected_path"] = str(path) if path else None
    return path


def _application_resume_path(
    candidate_id: str, recommendation_id: str, filename: str
) -> Path:
    """Canonical resolver used by both application-resume save and View."""
    path = _resolve_application_resume_path(
        candidate_id, _application_resume_storage_key(recommendation_id, filename)
    )
    if not path:
        raise ValueError("Invalid application resume storage key")
    return path


def _resume_editor_pdf_profile(values: dict, raw_data: dict) -> dict:
    """Build the PDF input directly from the canonical Resume Editor save values."""
    return {
        "name": values.get("name", ""),
        "email": values.get("email", ""),
        "phone": values.get("phone", ""),
        "location": values.get("location", ""),
        "headline": values.get("headline", ""),
        "bio": values.get("bio", ""),
        "keySkills": values.get("skills", []),
        "work_experience": values.get("work_experience", []),
        "education": values.get("education", []),
        "certifications": values.get("certifications", []),
        "projects": values.get("projects", []),
        "raw_data": raw_data,
    }


@api_router.get("/candidate/{candidate_id}/resume/updated/download")
async def download_updated_resume(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Download the PDF generated by the most recent Resume Editor save."""
    candidate = await _get_candidate_row(candidate_id)
    raw_data = _parse_raw_data(candidate.get("raw_data"))
    stored_path = raw_data.get("updated_resume_file_path")
    file_path = (
        Path(stored_path).resolve()
        if isinstance(stored_path, str) and stored_path
        else None
    )
    if not _is_candidate_resume_path(candidate_id, file_path) or not file_path.exists():
        raise HTTPException(status_code=404, detail="Updated resume PDF not found.")
    from profile_strength_service import _backfill_demonstrated_skill_evidence

    backfilled_raw = _backfill_demonstrated_skill_evidence(candidate, raw_data)
    normalized_skills = _normalize_skills(candidate.get("skills") or [])
    if backfilled_raw != raw_data or normalized_skills != (
        candidate.get("skills") or []
    ):
        async with SessionLocal() as db:
            await db.execute(
                text(
                    "UPDATE candidates SET skills = CAST(:skills AS jsonb), raw_data = "
                    "CAST(:raw_data AS jsonb), updated_at = now() WHERE id = :cid"
                ),
                {
                    "skills": json.dumps(normalized_skills),
                    "raw_data": json.dumps(backfilled_raw),
                    "cid": candidate_id,
                },
            )
            await db.commit()
        candidate["skills"], raw_data = normalized_skills, backfilled_raw
    filename = _pdf_filename(
        _pdf_safe_text(candidate.get("name")) or f"candidate_{candidate_id}",
        candidate_id,
    )
    return FileResponse(
        str(file_path),
        media_type=_document_media_type(file_path),
        filename=filename,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@api_router.get("/candidate/{candidate_id}/jobs/{rec_id}/resume/download")
async def download_application_resume(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Persist and download the edited PDF for the selected application."""
    candidate = await _get_candidate_row(candidate_id)
    # Ownership and job/company lookup are server-authoritative; never trust a
    # company name supplied by the browser for a persisted document.
    job = await _get_job_match_improvement_row(candidate_id, rec_id)
    raw_data = _parse_raw_data(candidate.get("raw_data"))
    source = raw_data.get("updated_resume_file_path")
    source_path = Path(source).resolve() if isinstance(source, str) and source else None
    if (
        not _is_candidate_resume_path(candidate_id, source_path)
        or not source_path.exists()
    ):
        raise HTTPException(status_code=404, detail="Updated resume PDF not found.")
    # The ownership-checked JOIN returns job_descriptions.company_name.  Do
    # not read a presentation alias: it was the route by which valid jobs were
    # previously persisted as generic ``company_<candidate>.pdf`` artifacts.
    company_name = str(job.get("company_name") or "").strip() or "Company"
    filename = _application_resume_filename(
        company_name, str(candidate.get("name") or "Candidate")
    )
    storage_key = _application_resume_storage_key(rec_id, filename)
    destination = _application_resume_path(candidate_id, rec_id, filename)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Persist the exact generated artifact before returning its download.  A
    # same-volume replace prevents View from ever observing a partial PDF.
    generated_pdf = source_path.read_bytes()
    temporary_destination = destination.with_name(
        f".{destination.name}.{uuid.uuid4().hex}.tmp"
    )
    try:
        temporary_destination.write_bytes(generated_pdf)
        os.replace(temporary_destination, destination)
    finally:
        if temporary_destination.exists():
            temporary_destination.unlink()
    logger.info(
        "[application-resume-save] candidate_id=%s recommendation_id=%s "
        "company_name=%r "
        "generated_pdf_written_to=%s canonical_relative_path=%r persistent_root=%s "
        "final_absolute_path=%s exists_after_write=%s bytes=%s",
        candidate_id,
        rec_id,
        company_name,
        destination,
        storage_key,
        (_candidate_storage_dir(candidate_id) / "application_resumes").resolve(),
        destination,
        destination.exists(),
        destination.stat().st_size if destination.exists() else None,
    )
    async with SessionLocal() as db:
        await db.execute(
            text(
                "\n            INSERT INTO candidate_application_resumes\n       "
                "         (candidate_id, recommendation_id, job_id, company_nam"
                "e, file_name, file_path)\n            VALUES (:cid, :rid, :jid,"
                " :company, :filename, :path)\n            ON CONFLICT (candidat"
                "e_id, recommendation_id) DO UPDATE SET\n                company"
                "_name=EXCLUDED.company_name, file_name=EXCLUDED.file_name,\n   "
                "             file_path=EXCLUDED.file_path, updated_at=now()\n  "
                "      "
            ),
            {
                "cid": candidate_id,
                "rid": rec_id,
                "jid": str(job.get("job_id") or "") or None,
                "company": company_name,
                "filename": filename,
                "path": storage_key,
            },
        )
        await db.commit()
    return FileResponse(
        str(destination),
        media_type="application/pdf",
        filename=filename,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------- Mutual Interest endpoints ----------


@api_router.get("/candidate/{candidate_id}/opportunities")
async def get_opportunities(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """
    Return recruiter-interested job opportunities for the given candidate.
    Scoped strictly by candidate_id — never returns another candidate's data.
    """
    candidate = await _get_candidate_row(candidate_id)
    if await _effective_profile_strength_percent(candidate_id, candidate) < 90:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "profile_strength_required",
                "message": "Profile Strength must be at least 90% to view opport"
                "unities.",
            },
        )
    async with SessionLocal() as db:
        rows = await db.execute(
            text("""
                SELECT
                    rir.id,
                    rir.job_id,
                    rir.request_status,
                    rir.recruiter_message,
                    rir.candidate_response,
                    rir.candidate_response_at,
                    rir.created_at,
                    jd.title,
                    jd.company_name,
                    jd.location,
                    jd.city,
                    jd.state,
                    jd.country,
                    jd.remote,
                    jd.description,
                    jd.requirements,
                    jd.skills
                FROM recruiter_interest_requests rir
                LEFT JOIN job_descriptions jd ON jd.id = rir.job_id
                WHERE rir.candidate_id = :cid
                  AND rir.request_status IN ('interested', 'pending')
                ORDER BY rir.created_at DESC
            """),
            {"cid": candidate_id},
        )
        results = rows.mappings().fetchall()
    # Defense in depth: recommendations are revalidated against the current
    # candidate location so stale rows cannot bypass the country boundary.
    results = [r for r in results if country_eligible(candidate, dict(r))]
    return [
        {
            "id": str(r["id"]),
            "job_id": str(r["job_id"]) if r["job_id"] else None,
            "request_status": r["request_status"],
            "recruiter_message": r["recruiter_message"],
            "candidate_response": r["candidate_response"],
            "candidate_response_at": r["candidate_response_at"].isoformat()
            if r["candidate_response_at"]
            else None,
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            "job": {
                "title": r["title"],
                "company": r["company_name"],
                "location": r["location"],
                "description": r["description"],
                "requirements": r["requirements"],
                "skills": r["skills"],
            },
        }
        for r in results
    ]


class OpportunityResponseIn(BaseModel):
    response: Literal["interested", "not_interested"]


class JobDismissRequest(BaseModel):
    reason: str | None = None


@api_router.post("/candidate/{candidate_id}/opportunities/{rec_id}/respond")
async def respond_to_opportunity(
    candidate_id: str,
    rec_id: str,
    body: OpportunityResponseIn,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    """
    Store the candidate's interest/rejection for a specific opportunity.
    Enforces candidate_id ownership — a candidate cannot respond on behalf of another.
    Prevents duplicate responses.
    On first response, durably enqueues an eve_outbound_events row and triggers delivery to Adam.
    """
    await _get_candidate_row(candidate_id)

    async with SessionLocal() as db:
        row = await db.execute(
            text("""
                SELECT id, candidate_response, adam_event_id, job_id, agency_id
                FROM recruiter_interest_requests
                WHERE id = :rid AND candidate_id = :cid
                LIMIT 1
            """),
            {"rid": rec_id, "cid": candidate_id},
        )
        rec = row.mappings().fetchone()
        if not rec:
            raise HTTPException(status_code=404, detail="Opportunity not found.")
        if rec["candidate_response"] is not None:
            return {
                "status": "already_responded",
                "candidate_response": rec["candidate_response"],
            }

        # Update candidate response state (existing logic — unchanged)
        await db.execute(
            text("""
                UPDATE recruiter_interest_requests
                SET candidate_response = :resp,
                    candidate_response_at = now(),
                    updated_at = now()
                WHERE id = :rid AND candidate_id = :cid
            """),
            {"resp": body.response, "rid": rec_id, "cid": candidate_id},
        )
        if body.response == "interested":
            if rec["job_id"]:
                await db.execute(
                    text(
                        "\n                        UPDATE candidate_job_recommendati"
                        "ons\n                        SET tracked_at = now()\n       "
                        "                 WHERE candidate_id = :cid AND job_id = :j"
                        "id AND tracked_at IS NULL\n                    "
                    ),
                    {"cid": candidate_id, "jid": str(rec["job_id"])},
                )

        # Enqueue outbound event to Adam — only if adam_event_id is present
        eve_event_id: str | None = None
        if rec["adam_event_id"] and rec["job_id"] and rec["agency_id"]:
            eve_event_id = str(uuid.uuid4())
            await db.execute(
                text("""
                    INSERT INTO eve_outbound_events
                        (eve_event_id, adam_event_id, candidate_id, job_id, agency_id,
                         response, status, attempt_count, next_retry_at, created_at)
                    VALUES
                        (:eid, :aeid, :cid, :jid, :aid,
                         :resp, 'pending', 0, now(), now())
                """),
                {
                    "eid": eve_event_id,
                    "aeid": str(rec["adam_event_id"]),
                    "cid": candidate_id,
                    "jid": str(rec["job_id"]),
                    "aid": str(rec["agency_id"]),
                    "resp": body.response,
                },
            )

        await db.commit()

    # Trigger immediate delivery attempt (fire-and-forget; retry worker handles failures)
    if eve_event_id:
        asyncio.ensure_future(_attempt_delivery(eve_event_id))

    return {"status": "ok", "candidate_response": body.response}


# ---------- Jobs endpoints ----------

FREE_DAILY_JOB_LIMIT = 3
# The daily allowance resets at midnight in the product timezone, not at the
# database server's midnight.
PRODUCT_TIMEZONE = os.environ.get("PRODUCT_TIMEZONE", "Asia/Kolkata")


def _product_current_date():
    """Return the product calendar date stored in daily job-access records."""
    return datetime.now(ZoneInfo(PRODUCT_TIMEZONE)).date()


def _has_active_subscription(candidate: dict) -> bool:
    """Read subscription state from the existing candidate record/profile payload."""
    raw_data = _parse_raw_data(candidate.get("raw_data"))
    subscription = _parse_raw_data(raw_data.get("subscription"))
    sources = (candidate, raw_data, subscription)
    if any(
        source.get(key) is True
        for source in sources
        for key in ("subscription_active", "is_subscribed", "is_active")
    ):
        return True
    statuses = [
        candidate.get("subscription_status"),
        raw_data.get("subscription_status"),
        subscription.get("status"),
    ]
    return any(
        str(status).lower() in {"active", "trialing", "trial"}
        for status in statuses
        if status is not None
    )


def _daily_job_limit_reached(used: int, request_more: bool) -> bool:
    return request_more and used >= FREE_DAILY_JOB_LIMIT


async def _claim_resume_fix_credits(
    candidate_id: str, candidate: dict, usage_date=None
) -> dict:
    """Atomically reserve three credits for one free-plan resume-fix click."""
    if _has_active_subscription(candidate):
        return {"claim_id": None, "remaining_credits": None, "is_subscribed": True}

    usage_date = usage_date or _product_current_date()
    async with SessionLocal() as db:
        # A candidate can have several browser tabs open, so all balance reads
        # and deductions happen under one lock rather than trusting the UI.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"resume-fix-credits:{candidate_id}"},
        )
        # The row is created lazily so candidates created before this feature
        # receive the same starter grant exactly once.
        await db.execute(
            text(
                "\n            INSERT INTO candidate_resume_fix_credit_balances "
                "(candidate_id, starter_credits_remaining)\n            VALUES ("
                ":cid, :starter_credits)\n            ON CONFLICT (candidate_id)"
                " DO NOTHING\n        "
            ),
            {"cid": candidate_id, "starter_credits": INITIAL_RESUME_FIX_CREDITS},
        )
        starter_result = await db.execute(
            text(
                "\n            SELECT starter_credits_remaining\n            FROM"
                " candidate_resume_fix_credit_balances\n            WHERE candid"
                "ate_id = :cid\n        "
            ),
            {"cid": candidate_id},
        )
        starter_remaining = starter_result.scalar() or 0

        if starter_remaining >= RESUME_FIX_CREDIT_COST:
            updated = await db.execute(
                text("""
                UPDATE candidate_resume_fix_credit_balances
                SET starter_credits_remaining = starter_credits_remaining - :cost
                WHERE candidate_id = :cid
                  AND starter_credits_remaining >= :cost
                RETURNING starter_credits_remaining
            """),
                {"cid": candidate_id, "cost": RESUME_FIX_CREDIT_COST},
            )
            remaining = updated.scalar()
            if remaining is None:
                # Defensive recheck for a non-standard database isolation mode.
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "resume_fix_credits_insufficient",
                        "message": "Upgrade your plan to keep using Fix My Resume.",
                        "remaining_credits": 0,
                    },
                )
            inserted = await db.execute(
                text(
                    "\n                INSERT INTO candidate_resume_fix_credit_claim"
                    "s (candidate_id, usage_date, credit_source)\n                VA"
                    "LUES (:cid, :usage_date, 'starter') RETURNING id\n            "
                ),
                {"cid": candidate_id, "usage_date": usage_date},
            )
            claim_id = str(inserted.scalar())
            # Surface the newly active daily balance immediately after the
            # last usable starter action, rather than showing an unusable 1–2.
            if remaining < RESUME_FIX_CREDIT_COST:
                daily_result = await db.execute(
                    text(
                        "\n                    SELECT COUNT(*) FROM candidate_resume"
                        "_fix_credit_claims\n                    WHERE candidate_id "
                        "= :cid AND usage_date = :usage_date AND credit_source = 'd"
                        "aily'\n                "
                    ),
                    {"cid": candidate_id, "usage_date": usage_date},
                )
                daily_used = (daily_result.scalar() or 0) * RESUME_FIX_CREDIT_COST
                await db.commit()
                return {
                    "claim_id": claim_id,
                    "remaining_credits": max(
                        0, FREE_DAILY_RESUME_FIX_CREDITS - daily_used
                    ),
                    "credit_phase": "daily",
                    "is_subscribed": False,
                }
            await db.commit()
            return {
                "claim_id": claim_id,
                "remaining_credits": remaining,
                "credit_phase": "starter",
                "is_subscribed": False,
            }

        # A leftover one or two starter credits cannot fund a 3-credit action.
        # At that point the non-carrying daily allowance becomes the usable pool.
        result = await db.execute(
            text(
                "\n            SELECT COUNT(*) FROM candidate_resume_fix_cre"
                "dit_claims\n            WHERE candidate_id = :cid AND usage"
                "_date = :usage_date AND credit_source = 'daily'\n        "
            ),
            {"cid": candidate_id, "usage_date": usage_date},
        )
        used_credits = (result.scalar() or 0) * RESUME_FIX_CREDIT_COST
        remaining = max(0, FREE_DAILY_RESUME_FIX_CREDITS - used_credits)
        if remaining < RESUME_FIX_CREDIT_COST:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "resume_fix_credits_insufficient",
                    "message": "Upgrade your plan to keep using Fix My Resume.",
                    "remaining_credits": remaining,
                },
            )
        inserted = await db.execute(
            text(
                "\n            INSERT INTO candidate_resume_fix_credit_claims (c"
                "andidate_id, usage_date, credit_source)\n            VALUES (:c"
                "id, :usage_date, 'daily') RETURNING id\n        "
            ),
            {"cid": candidate_id, "usage_date": usage_date},
        )
        claim_id = inserted.scalar()
        await db.commit()
    return {
        "claim_id": str(claim_id),
        "remaining_credits": remaining - RESUME_FIX_CREDIT_COST,
        "credit_phase": "daily",
        "is_subscribed": False,
    }


RAZORPAY_PLAN_AMOUNT_PAISE = 300000
RAZORPAY_PLAN_NAME = "Eve Candidate — 3 months"
RAZORPAY_PLAN_ID = "candidate_3_month"


async def _ensure_candidate_billing_tables() -> None:
    """Keep the candidate payment ledger separate from recruiter subscriptions."""
    async with SessionLocal() as db:
        await db.execute(
            text(
                "\n            CREATE TABLE IF NOT EXISTS candidate_subscription"
                "s (\n              id uuid PRIMARY KEY, candidate_id uuid NOT N"
                "ULL, plan_name text NOT NULL,\n              amount_paise integ"
                "er NOT NULL, status text NOT NULL, starts_at timestamptz,\n    "
                "          expires_at timestamptz, razorpay_order_id text UNIQU"
                "E, razorpay_payment_id text UNIQUE,\n              created_at t"
                "imestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT "
                "NULL DEFAULT now()\n            )\n        "
            )
        )
        await db.execute(
            text(
                "\n            CREATE TABLE IF NOT EXISTS candidate_payment_atte"
                "mpts (\n              id uuid PRIMARY KEY, candidate_id uuid NO"
                "T NULL, subscription_id uuid NOT NULL,\n              amount_pa"
                "ise integer NOT NULL, currency text NOT NULL DEFAULT 'INR', st"
                "atus text NOT NULL,\n              razorpay_order_id text UNIQU"
                "E NOT NULL, razorpay_payment_id text UNIQUE,\n              raz"
                "orpay_signature text, receipt text, provider_payload jsonb,\n  "
                "            created_at timestamptz NOT NULL DEFAULT now(), upd"
                "ated_at timestamptz NOT NULL DEFAULT now()\n            )\n     "
                "   "
            )
        )
        await db.execute(
            text(
                "CREATE TABLE IF NOT EXISTS subscription_coupons (\n          id"
                " uuid PRIMARY KEY, code text UNIQUE NOT NULL, active boolean N"
                "OT NULL DEFAULT true,\n          price_paise integer NOT NULL, "
                "duration_months integer NOT NULL, plan_id text NOT NULL,\n     "
                "     per_candidate_usage integer NOT NULL DEFAULT 1, starts_at"
                " timestamptz, ends_at timestamptz,\n          created_at timest"
                "amptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL "
                "DEFAULT now())"
            )
        )
        await db.execute(
            text(
                "CREATE TABLE IF NOT EXISTS subscription_coupon_redemptions (\n "
                "         id uuid PRIMARY KEY, coupon_id uuid NOT NULL REFERENC"
                "ES subscription_coupons(id), candidate_id uuid NOT NULL,\n     "
                "     payment_attempt_id uuid UNIQUE, created_at timestamptz NO"
                "T NULL DEFAULT now(), UNIQUE(coupon_id, candidate_id))"
            )
        )
        await db.execute(
            text(
                "INSERT INTO subscription_coupons (id, code, price_paise, durat"
                "ion_months, plan_id)\n          VALUES (:id, 'NEWUSER', 59900, "
                "2, :plan) ON CONFLICT (code) DO NOTHING"
            ),
            {"id": str(uuid.uuid4()), "plan": RAZORPAY_PLAN_ID},
        )
        await db.commit()


def _razorpay_credentials() -> tuple[str, str]:
    key_id, key_secret = os.getenv("RAZORPAY_KEY_ID"), os.getenv("RAZORPAY_KEY_SECRET")
    if not key_id or not key_secret:
        raise HTTPException(status_code=503, detail="Payments are not configured.")
    return key_id, key_secret


async def _activate_candidate_subscription(
    candidate_id: str, order_id: str, payment_id: str, signature: str, payload: dict
) -> dict:
    """Idempotently activate only after a server-side signature check."""
    now = datetime.now(UTC)
    expires = now + timedelta(days=90)
    async with SessionLocal() as db:
        attempt = await db.execute(
            text(
                "\n            UPDATE candidate_payment_attempts SET status "
                "= 'paid', razorpay_payment_id = :payment_id,\n             "
                " razorpay_signature = :signature, provider_payload = CAST("
                ":payload AS jsonb), updated_at = now()\n            WHERE c"
                "andidate_id = :cid AND razorpay_order_id = :order_id\n     "
                "       RETURNING subscription_id, amount_paise\n        "
            ),
            {
                "cid": candidate_id,
                "order_id": order_id,
                "payment_id": payment_id,
                "signature": signature,
                "payload": json.dumps(payload, default=str),
            },
        )
        attempt_row = attempt.mappings().first()
        subscription_id = attempt_row["subscription_id"] if attempt_row else None
        if not subscription_id:
            raise HTTPException(status_code=400, detail="Unknown payment order.")
        if attempt_row and attempt_row["amount_paise"] == 59900:
            expires = now + timedelta(days=60)
        await db.execute(
            text(
                "\n            UPDATE candidate_subscriptions SET status = 'acti"
                "ve', starts_at = COALESCE(starts_at, :starts_at),\n            "
                "  expires_at = GREATEST(COALESCE(expires_at, :starts_at), :exp"
                "ires_at),\n              razorpay_payment_id = :payment_id, upd"
                "ated_at = now()\n            WHERE id = :subscription_id\n      "
                "  "
            ),
            {
                "subscription_id": subscription_id,
                "starts_at": now,
                "expires_at": expires,
                "payment_id": payment_id,
            },
        )
        if attempt_row and attempt_row["amount_paise"] == 59900:
            await db.execute(
                text(
                    "INSERT INTO subscription_coupon_redemptions (id, coupon_id, ca"
                    "ndidate_id, payment_attempt_id)\n              SELECT :id, c.id"
                    ", :cid, a.id FROM subscription_coupons c JOIN candidate_paymen"
                    "t_attempts a ON a.razorpay_order_id=:order\n              WHERE"
                    " c.code='NEWUSER' ON CONFLICT (coupon_id, candidate_id) DO NOT"
                    "HING"
                ),
                {"id": str(uuid.uuid4()), "cid": candidate_id, "order": order_id},
            )
        await db.commit()
    return {
        "status": "active",
        "starts_at": now.isoformat(),
        "expires_at": expires.isoformat(),
    }


@api_router.post("/candidate/{candidate_id}/billing/coupons/apply")
async def apply_candidate_coupon(
    candidate_id: str,
    body: CouponApplyRequest,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    await _get_candidate_row(candidate_id)
    await _ensure_candidate_billing_tables()
    async with SessionLocal() as db:
        coupon = (
            (
                await db.execute(
                    text(
                        (
                            "SELECT * FROM subscription_coupons WHERE code=:code AND "
                            "plan_id=:plan AND active AND (starts_at IS NULL OR s"
                            "tarts_at<=now()) "
                            "AND (ends_at IS NULL OR ends_at>=now())"
                        )
                    ),
                    {"code": body.coupon_code.strip().upper(), "plan": body.plan_id},
                )
            )
            .mappings()
            .first()
        )
        used = (
            coupon
            and (
                await db.execute(
                    text(
                        "SELECT 1 FROM subscription_coupon_redemptions WHERE "
                        "coupon_id=:coupon AND candidate_id=:cid"
                    ),
                    {"coupon": coupon["id"], "cid": candidate_id},
                )
            ).first()
        )
    if not coupon:
        raise HTTPException(status_code=400, detail="Invalid coupon code.")
    if used:
        raise HTTPException(
            status_code=400, detail="This coupon has already been used."
        )
    return {
        "valid": True,
        "coupon_code": coupon["code"],
        "original_price": 3000,
        "discounted_price": coupon["price_paise"] / 100,
        "original_duration_months": 3,
        "discounted_duration_months": coupon["duration_months"],
    }


@api_router.post("/candidate/{candidate_id}/billing/orders")
async def create_candidate_billing_order(
    candidate_id: str,
    body: CouponApplyRequest = CouponApplyRequest(),  # noqa: B008
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    candidate = await _get_candidate_row(candidate_id)
    if _has_active_subscription(candidate):
        raise HTTPException(
            status_code=409, detail="An active subscription already exists."
        )
    await _ensure_candidate_billing_tables()
    key_id, key_secret = _razorpay_credentials()
    amount = RAZORPAY_PLAN_AMOUNT_PAISE
    duration = 3
    if body.coupon_code:
        async with SessionLocal() as db:
            coupon = (
                (
                    await db.execute(
                        text(
                            (
                                "SELECT * FROM subscription_coupons WHERE code=:code "
                                "AND "
                                "plan_id=:plan AND active"
                            )
                        ),
                        {
                            "code": body.coupon_code.strip().upper(),
                            "plan": body.plan_id,
                        },
                    )
                )
                .mappings()
                .first()
            )
            used = (
                coupon
                and (
                    await db.execute(
                        text(
                            "SELECT 1 FROM subscription_coupon_redemptions WHERE "
                            "coupon_id=:coupon AND candidate_id=:cid"
                        ),
                        {"coupon": coupon["id"], "cid": candidate_id},
                    )
                ).first()
            )
        if not coupon or used:
            raise HTTPException(
                status_code=400, detail="Coupon is not available for this account."
            )
        amount, duration = coupon["price_paise"], coupon["duration_months"]
    receipt = f"eve_{candidate_id.replace('-', '')[:18]}_{uuid.uuid4().hex[:10]}"
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            "https://api.razorpay.com/v1/orders",
            auth=(key_id, key_secret),
            json={
                "amount": amount,
                "currency": "INR",
                "receipt": receipt,
                "notes": {
                    "candidate_id": candidate_id,
                    "plan": RAZORPAY_PLAN_ID,
                    "coupon": body.coupon_code or "",
                },
            },
        )
    if response.is_error:
        logger.error(
            "Razorpay order creation failed with status %s", response.status_code
        )
        raise HTTPException(
            status_code=502, detail="Unable to start payment. Please try again."
        )
    order = response.json()
    subscription_id = str(uuid.uuid4())
    async with SessionLocal() as db:
        await db.execute(
            text("""INSERT INTO candidate_subscriptions
            (id, candidate_id, plan_name, amount_paise, status, razorpay_order_id)
            VALUES (:id, :cid, :plan, :amount, 'pending', :order_id)"""),
            {
                "id": subscription_id,
                "cid": candidate_id,
                "plan": RAZORPAY_PLAN_NAME,
                "amount": amount,
                "order_id": order["id"],
            },
        )
        await db.execute(
            text(
                "INSERT INTO candidate_payment_attempts\n            (id, candid"
                "ate_id, subscription_id, amount_paise, status, razorpay_order_"
                "id, receipt, provider_payload)\n            VALUES (:id, :cid, "
                ":subscription_id, :amount, 'created', :order_id, :receipt, CAS"
                "T(:payload AS jsonb))"
            ),
            {
                "id": str(uuid.uuid4()),
                "cid": candidate_id,
                "subscription_id": subscription_id,
                "amount": amount,
                "order_id": order["id"],
                "receipt": receipt,
                "payload": json.dumps(order),
            },
        )
        await db.commit()
    return {
        "key_id": key_id,
        "order_id": order["id"],
        "amount": amount,
        "currency": "INR",
        "name": "Eve",
        "description": f"₹{amount / 100:,.0f} / {duration} months",
        "prefill": {
            "name": candidate.get("name") or "",
            "email": candidate.get("email") or "",
        },
    }


@api_router.post("/candidate/{candidate_id}/billing/verify")
async def verify_candidate_billing_payment(
    candidate_id: str,
    body: RazorpayVerificationRequest,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    await _ensure_candidate_billing_tables()
    key_id, secret = _razorpay_credentials()
    expected = hmac.new(
        secret.encode(),
        f"{body.razorpay_order_id}|{body.razorpay_payment_id}".encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, body.razorpay_signature):
        raise HTTPException(status_code=400, detail="Invalid payment signature.")
    async with httpx.AsyncClient(timeout=15) as client:
        payment_response = await client.get(
            f"https://api.razorpay.com/v1/payments/{body.razorpay_payment_id}",
            auth=(key_id, secret),
        )
    if payment_response.is_error:
        raise HTTPException(status_code=502, detail="Unable to confirm payment status.")
    payment = payment_response.json()
    async with SessionLocal() as db:
        expected_amount = (
            await db.execute(
                text(
                    "SELECT amount_paise FROM candidate_payment_attempts WHERE "
                    "candidate_id=:cid AND razorpay_order_id=:order"
                ),
                {"cid": candidate_id, "order": body.razorpay_order_id},
            )
        ).scalar()
    if (
        payment.get("order_id") != body.razorpay_order_id
        or payment.get("status") != "captured"
        or payment.get("amount") != expected_amount
        or payment.get("currency") != "INR"
    ):
        raise HTTPException(
            status_code=400, detail="Payment is not captured for this subscription."
        )
    return await _activate_candidate_subscription(
        candidate_id,
        body.razorpay_order_id,
        body.razorpay_payment_id,
        body.razorpay_signature,
        payment,
    )


@api_router.post("/webhooks/razorpay")
async def razorpay_webhook(request: StarletteRequest):
    raw_body = await request.body()
    signature = request.headers.get("X-Razorpay-Signature", "")
    webhook_secret = os.getenv("RAZORPAY_WEBHOOK_SECRET")
    if not webhook_secret or not hmac.compare_digest(
        hmac.new(webhook_secret.encode(), raw_body, hashlib.sha256).hexdigest(),
        signature,
    ):
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")
    event = json.loads(raw_body)
    payment = event.get("payload", {}).get("payment", {}).get("entity", {})
    await _ensure_candidate_billing_tables()
    if event.get("event") == "payment.failed" and payment.get("order_id"):
        async with SessionLocal() as db:
            await db.execute(
                text(
                    "UPDATE candidate_payment_attempts SET status = 'failed', "
                    "provider_payload = CAST(:payload AS jsonb), updated_"
                    "at = now() WHERE "
                    "razorpay_order_id = :order_id"
                ),
                {"order_id": payment["order_id"], "payload": json.dumps(event)},
            )
            await db.commit()
    elif (
        event.get("event") == "payment.captured"
        and payment.get("order_id")
        and payment.get("id")
    ):
        async with SessionLocal() as db:
            owner = await db.execute(
                text(
                    "SELECT candidate_id FROM candidate_payment_attempts WHERE "
                    "razorpay_order_id = :order_id"
                ),
                {"order_id": payment["order_id"]},
            )
            candidate_id = owner.scalar()
        if candidate_id:
            await _activate_candidate_subscription(
                str(candidate_id), payment["order_id"], payment["id"], "webhook", event
            )
    return {"ok": True}


@api_router.get("/candidate/{candidate_id}/billing")
async def get_candidate_billing(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    await _get_candidate_row(candidate_id)
    await _ensure_candidate_billing_tables()
    async with SessionLocal() as db:
        sub = (
            (
                await db.execute(
                    text(
                        (
                            "SELECT plan_name, status, starts_at, expires_at, raz"
                            "orpay_paym"
                            "ent_id\n            FROM candidate_subscriptions WHER"
                            "E candidat"
                            "e_id = :cid ORDER BY created_at DESC LIMIT 1"
                        )
                    ),
                    {"cid": candidate_id},
                )
            )
            .mappings()
            .fetchone()
        )
        history = (
            (
                await db.execute(
                    text(
                        (
                            "SELECT status, amount_paise, razorpay_order_id, razo"
                            "rpay_payme"
                            "nt_id, receipt, created_at\n            FROM candidat"
                            "e_payment_"
                            "attempts WHERE candidate_id = :cid ORDER BY created_"
                            "at DESC"
                        )
                    ),
                    {"cid": candidate_id},
                )
            )
            .mappings()
            .fetchall()
        )
    active = bool(
        sub
        and sub["status"] == "active"
        and sub["expires_at"]
        and sub["expires_at"] > datetime.now(UTC)
    )
    return {
        "status": "Active" if active else "Free",
        "plan": "₹3,000 / 3 months" if active else "Free",
        "subscription_start": sub["starts_at"].isoformat()
        if active and sub["starts_at"]
        else None,
        "subscription_expiry": sub["expires_at"].isoformat()
        if active and sub["expires_at"]
        else None,
        "payment_status": "paid"
        if active
        else (sub["status"] if sub else "not_started"),
        "payment_id": sub["razorpay_payment_id"] if sub else None,
        "history": [dict(row) for row in history],
    }


async def _get_resume_fix_credit_balance(
    candidate_id: str, candidate: dict, usage_date=None
) -> dict:
    """Return the backend-authoritative starter or current daily balance."""
    if _has_active_subscription(candidate):
        return {"remaining_credits": None, "is_subscribed": True}

    usage_date = usage_date or _product_current_date()
    async with SessionLocal() as db:
        await db.execute(
            text(
                "\n            INSERT INTO candidate_resume_fix_credit_balances "
                "(candidate_id, starter_credits_remaining)\n            VALUES ("
                ":cid, :starter_credits)\n            ON CONFLICT (candidate_id)"
                " DO NOTHING\n        "
            ),
            {"cid": candidate_id, "starter_credits": INITIAL_RESUME_FIX_CREDITS},
        )
        starter_result = await db.execute(
            text("""
            SELECT starter_credits_remaining
            FROM candidate_resume_fix_credit_balances
            WHERE candidate_id = :cid
        """),
            {"cid": candidate_id},
        )
        starter_remaining = starter_result.scalar() or 0
        if starter_remaining >= RESUME_FIX_CREDIT_COST:
            await db.commit()
            return {
                "remaining_credits": starter_remaining,
                "credit_phase": "starter",
                "is_subscribed": False,
            }
        result = await db.execute(
            text(
                "\n            SELECT COUNT(*) FROM candidate_resume_fix_cre"
                "dit_claims\n            WHERE candidate_id = :cid AND usage"
                "_date = :usage_date AND credit_source = 'daily'\n        "
            ),
            {"cid": candidate_id, "usage_date": usage_date},
        )
        used_credits = (result.scalar() or 0) * RESUME_FIX_CREDIT_COST
        await db.commit()
    return {
        "remaining_credits": max(0, FREE_DAILY_RESUME_FIX_CREDITS - used_credits),
        "credit_phase": "daily",
        "is_subscribed": False,
    }


async def _validate_resume_fix_credit_claim(
    candidate_id: str, candidate: dict, claim_id: str | None, rec_id: str | None = None
) -> None:
    """Ensure free-plan saves came from a charged Fix My Resume click."""
    if _has_active_subscription(candidate):
        return
    claim_present = bool(claim_id)
    claim_format_valid = False
    candidate_match = False
    already_consumed = False

    if claim_present:
        try:
            uuid.UUID(str(claim_id))
            claim_format_valid = True
        except (ValueError, TypeError, AttributeError):
            pass

    if claim_format_valid:
        async with SessionLocal() as db:
            if rec_id:
                inspected = await db.execute(
                    text("""
                    SELECT c.id, c.candidate_id, c.consumed_at,
                           c.entitlement_id, e.candidate_id AS entitlement_candidate_id,
                           e.job_id, cjr.job_id AS canonical_job_id
                    FROM candidate_resume_fix_credit_claims c
                    JOIN candidate_resume_fix_entitlements e ON e.id = c.entitlement_id
                    JOIN candidate_job_recommendations cjr ON cjr.id = :rid
                    WHERE c.id = :claim_id
                """),
                    {"claim_id": claim_id, "rid": rec_id},
                )
            else:
                inspected = await db.execute(
                    text("""
                    SELECT candidate_id, consumed_at
                    FROM candidate_resume_fix_credit_claims
                    WHERE id = :claim_id
                """),
                    {"claim_id": claim_id},
                )
            row = inspected.first()
            if row is not None:
                row_candidate_id = row[0] if not rec_id else row[1]
                consumed_at = row[1] if not rec_id else row[2]
                candidate_match = str(row_candidate_id) == str(candidate_id)
                already_consumed = consumed_at is not None

    def log_diagnostic(result: str) -> None:
        logger.info(
            "resume_fix_claim_diagnostic candidate_id=%s claim_present=%s "
            "claim_format_valid=%s "
            "candidate_match=%s already_consumed=%s validation_result=%s",
            candidate_id,
            str(claim_present).lower(),
            str(claim_format_valid).lower(),
            str(candidate_match).lower(),
            str(already_consumed).lower(),
            result,
        )

    if not claim_format_valid:
        log_diagnostic("failure")
        raise HTTPException(
            status_code=403,
            detail={
                "code": "resume_fix_credits_insufficient",
                "message": "Upgrade your plan to keep using Fix My Resume.",
            },
        )
    recommendation_validation = ""
    if rec_id:
        recommendation_validation = """
              AND EXISTS (
                SELECT 1
                FROM candidate_resume_fix_entitlements AS e
                INNER JOIN candidate_job_recommendations AS cjr
                    ON cjr.id = :rec_id
                WHERE e.id = c.entitlement_id
                  AND e.candidate_id = :cid
                  AND e.job_id = cjr.job_id
                  AND cjr.candidate_id = :cid
              )
        """
    async with SessionLocal() as db:
        result = await db.execute(
            text(f"""
            UPDATE candidate_resume_fix_credit_claims c SET consumed_at = now()
            WHERE c.id = :claim_id AND c.candidate_id = :cid AND c.consumed_at IS NULL
              {recommendation_validation}
            RETURNING id
        """),
            {"claim_id": claim_id, "cid": candidate_id, "rec_id": rec_id},
        )
        if result.scalar() is None:
            log_diagnostic("failure")
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "resume_fix_credits_insufficient",
                    "message": "Upgrade your plan to keep using Fix My Resume.",
                },
            )
        await db.commit()
    log_diagnostic("success")


async def _claim_resume_fix_entitlement(
    candidate_id: str, candidate: dict, rec_id: str, usage_date=None
) -> dict:
    """Authorize one editor for the canonical job, charging only its first use."""
    if _has_active_subscription(candidate):
        return {"claim_id": None, "remaining_credits": None, "is_subscribed": True}
    usage_date = usage_date or _product_current_date()
    async with SessionLocal() as db:
        canonical = await db.execute(
            text("""
            SELECT cjr.id AS recommendation_id, cjr.job_id
            FROM candidate_job_recommendations cjr
            JOIN job_descriptions jd ON jd.id = cjr.job_id
            WHERE cjr.id = :rid AND cjr.candidate_id = :cid
            LIMIT 1
        """),
            {"rid": rec_id, "cid": candidate_id},
        )
        job = canonical.mappings().first()
        if not job:
            raise HTTPException(status_code=404, detail="Recommendation not found.")
        job_id, recommendation_id = job["job_id"], job["recommendation_id"]
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"resume-fix-entitlement:{candidate_id}:{job_id}"},
        )
        entitlement = (
            await db.execute(
                text("""
            SELECT id FROM candidate_resume_fix_entitlements
            WHERE candidate_id = :cid AND job_id = :jid
            FOR UPDATE
        """),
                {"cid": candidate_id, "jid": job_id},
            )
        ).scalar()
        if entitlement:
            unused = (
                await db.execute(
                    text(
                        "\n                SELECT id FROM candidate_resume_fix_credi"
                        "t_claims\n                WHERE entitlement_id = :eid AND c"
                        "andidate_id = :cid AND consumed_at IS NULL\n               "
                        " ORDER BY created_at LIMIT 1\n            "
                    ),
                    {"eid": entitlement, "cid": candidate_id},
                )
            ).scalar()
            if unused:
                await db.commit()
                return {
                    "claim_id": str(unused),
                    "remaining_credits": None,
                    "is_subscribed": False,
                }
            inserted = await db.execute(
                text(
                    "\n                INSERT INTO candidate_resume_fix_credit_claim"
                    "s\n                    (candidate_id, usage_date, credit_source"
                    ", entitlement_id, claim_kind, credit_cost)\n                VAL"
                    "UES (:cid, :usage_date, 'entitlement_repeat', :eid, 'editor_re"
                    "peat', 0)\n                RETURNING id\n            "
                ),
                {"cid": candidate_id, "usage_date": usage_date, "eid": entitlement},
            )
            claim_id = inserted.scalar()
            await db.commit()
            return {
                "claim_id": str(claim_id),
                "remaining_credits": None,
                "is_subscribed": False,
            }

        # Keep the existing candidate-level balance semantics, inside this same transaction.
        await db.execute(
            text(
                "\n            INSERT INTO candidate_resume_fix_credit_balan"
                "ces (candidate_id, starter_credits_remaining)\n            "
                "VALUES (:cid, :starter) ON CONFLICT (candidate_id) DO NOTH"
                "ING\n        "
            ),
            {"cid": candidate_id, "starter": INITIAL_RESUME_FIX_CREDITS},
        )
        starter = (
            await db.execute(
                text(
                    "SELECT starter_credits_remaining\n            FROM candidat"
                    "e_resume_fix_credit_balances WHERE candidate_id = :cid FOR"
                    " UPDATE"
                ),
                {"cid": candidate_id},
            )
        ).scalar() or 0
        source = "starter"
        remaining = starter
        if starter >= RESUME_FIX_CREDIT_COST:
            remaining = (
                await db.execute(
                    text("""UPDATE candidate_resume_fix_credit_balances
                SET starter_credits_remaining = starter_credits_remaining - :cost
                WHERE candidate_id = :cid AND starter_credits_remaining >= :cost
                RETURNING starter_credits_remaining"""),
                    {"cid": candidate_id, "cost": RESUME_FIX_CREDIT_COST},
                )
            ).scalar()
        else:
            used = (
                await db.execute(
                    text(
                        "SELECT COUNT(*) FROM candidate_resume_fix_credit_claims\n  "
                        "              WHERE candidate_id = :cid AND usage_date = :"
                        "usage_date AND credit_source = 'daily'"
                    ),
                    {"cid": candidate_id, "usage_date": usage_date},
                )
            ).scalar() or 0
            remaining = FREE_DAILY_RESUME_FIX_CREDITS - used * RESUME_FIX_CREDIT_COST
            if remaining < RESUME_FIX_CREDIT_COST:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "resume_fix_credits_insufficient",
                        "message": "Upgrade your plan to keep using Fix My Resume.",
                        "remaining_credits": max(0, remaining),
                    },
                )
            source = "daily"
        if remaining is None:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "resume_fix_credits_insufficient",
                    "message": "Upgrade your plan to keep using Fix My Resume.",
                    "remaining_credits": 0,
                },
            )
        entitlement = (
            await db.execute(
                text(
                    "INSERT INTO candidate_resume_fix_entitlements\n            (can"
                    "didate_id, job_id, recommendation_id) VALUES (:cid, :jid, :rid"
                    ") RETURNING id"
                ),
                {"cid": candidate_id, "jid": job_id, "rid": recommendation_id},
            )
        ).scalar()
        claim_id = (
            await db.execute(
                text(
                    "INSERT INTO candidate_resume_fix_credit_claims\n       "
                    "     (candidate_id, usage_date, credit_source, entitle"
                    "ment_id, claim_kind, credit_cost)\n            VALUES ("
                    ":cid, :usage_date, :source, :eid, 'charged', 3) RETURN"
                    "ING id"
                ),
                {
                    "cid": candidate_id,
                    "usage_date": usage_date,
                    "source": source,
                    "eid": entitlement,
                },
            )
        ).scalar()
        await db.execute(
            text(
                "UPDATE candidate_resume_fix_entitlements SET first_claim_id = :claim "
                "WHERE id = :eid"
            ),
            {"claim": claim_id, "eid": entitlement},
        )
        await db.commit()
    return {
        "claim_id": str(claim_id),
        "remaining_credits": remaining - RESUME_FIX_CREDIT_COST
        if source == "daily"
        else remaining,
        "credit_phase": source,
        "is_subscribed": False,
    }


@api_router.post("/candidate/{candidate_id}/jobs/{rec_id}/resume-fix-credit-claim")
async def claim_resume_fix_credits(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Charge a free candidate before opening a job-scoped resume editor."""
    candidate = await _get_candidate_row(candidate_id)
    return await _claim_resume_fix_entitlement(candidate_id, candidate, rec_id)


@api_router.get("/candidate/{candidate_id}/resume-fix-credits")
async def get_resume_fix_credit_balance(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Expose the backend-authoritative daily Fix My Resume balance."""
    candidate = await _get_candidate_row(candidate_id)
    return await _get_resume_fix_credit_balance(candidate_id, candidate)


async def _claim_daily_job_access(
    candidate_id: str, candidate: dict, request_more: bool = False, access_date=None
) -> bool:
    """Persist and enforce the free daily job allowance. Returns whether it applies."""
    if _has_active_subscription(candidate):
        return False

    access_date = access_date or _product_current_date()
    async with SessionLocal() as db:
        # Serialise claims for one candidate/day so separate devices cannot each
        # receive a different free batch.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"daily-job-access:{candidate_id}"},
        )
        used_row = await db.execute(
            text("""
            SELECT COUNT(*) FROM candidate_daily_job_access
            WHERE candidate_id = :cid AND access_date = :access_date
        """),
            {"cid": candidate_id, "access_date": access_date},
        )
        used = used_row.scalar() or 0
        if _daily_job_limit_reached(used, request_more):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "daily_job_limit_reached",
                    "message": "Unlock more jobs by subscribing.",
                },
            )

        slots = max(0, FREE_DAILY_JOB_LIMIT - used)
        if slots:
            candidates = await db.execute(
                text("""
                SELECT cjr.id
                FROM candidate_job_recommendations cjr
                WHERE cjr.candidate_id = :cid AND cjr.hidden_at IS NULL
                  AND NOT EXISTS (
                    SELECT 1 FROM candidate_daily_job_access access
                    WHERE access.candidate_id = cjr.candidate_id
                      AND access.recommendation_id = cjr.id
                  )
                ORDER BY cjr.recommendation_rank ASC NULLS LAST,
                         cjr.match_score DESC NULLS LAST
                LIMIT :slots
            """),
                {"cid": candidate_id, "slots": slots},
            )
            for row in candidates.fetchall():
                await db.execute(
                    text(
                        "\n                    INSERT INTO candidate_daily_job_a"
                        "ccess\n                        (candidate_id, recommend"
                        "ation_id, access_date)\n                    VALUES (:ci"
                        "d, :rid, :access_date)\n                    ON CONFLICT"
                        " (candidate_id, recommendation_id, access_date) DO NOT"
                        "HING\n                "
                    ),
                    {
                        "cid": candidate_id,
                        "rid": str(row[0]),
                        "access_date": access_date,
                    },
                )
        await db.commit()
    return True


@api_router.get("/candidate/{candidate_id}/jobs")
async def get_candidate_jobs(
    candidate_id: str,
    request_more: bool = False,
    type: str | None = None,
    response: Response = None,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    """Return semantic job recommendations for this candidate, joined with job_descriptions."""
    candidate = await _get_candidate_row(candidate_id)
    from profile_strength_service import get_canonical_preferences

    # The stored candidate preference is authoritative; clients cannot switch
    # recommendation categories through the query parameter.
    opportunity_type = (
        _normalize_opportunity_type(
            candidate.get("opportunity_type")
            or get_canonical_preferences(candidate, candidate.get("_prefs_row")).get(
                "opportunity_type"
            )
        )
        or "jobs"
    )
    if not _voice_intake_completed_for_matching(candidate):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "voice_intake_required",
                "message": "Complete Voice Intake before personalized job recomm"
                "endations are available.",
            },
        )
    if await _effective_profile_strength_percent(candidate_id, candidate) < 90:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "profile_strength_required",
                "message": "Profile Strength must be at least 90% to view jobs.",
            },
        )

    from candidate_job_matching_service import (
        stored_recommendation_relevance,
        stored_recommendation_experience_eligibility,
    )

    # A stored row is not current until a full refresh has successfully
    # committed for the candidate's latest matching profile revision. Return
    # an empty current set while that refresh is pending or failed rather than
    # exposing recommendations produced from an older profile.
    current_revision = int(candidate.get("matching_profile_revision") or 0)
    refreshed_revision = candidate.get("last_full_recommendation_revision")
    if current_revision and int(refreshed_revision or -1) != current_revision:
        if response is not None:
            response.headers["X-Recommendations-Pending"] = "true"
        return []

    async def eligible_recommendation_ids(db):
        rows = await db.execute(
            text("""
            SELECT cjr.id, jd.title, jd.description, jd.requirements,
                   jd.skills, jd.skills_required, jd.experience_required,
                   jd.location, jd.city, jd.state, jd.country,
                   jd.employment_type, jd.remote, jd.remote_policy,
                   jd.structured_data, jd.industry, jd.salary_range
            FROM candidate_job_recommendations cjr
            JOIN job_descriptions jd ON jd.id = cjr.job_id
            WHERE cjr.candidate_id = :cid AND cjr.hidden_at IS NULL
              AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
        """),
            {"cid": candidate_id, "opportunity_type": opportunity_type},
        )
        eligible = []
        for row in rows.mappings().all():
            job = dict(row)
            if stored_recommendation_relevance(candidate, job)["eligible"]:
                eligible.append(str(job["id"]))
        return eligible

    async with SessionLocal() as db:
        eligible_ids = await eligible_recommendation_ids(db)
    eligible_clause = "cjr.id = ANY(CAST(:eligible_ids AS uuid[]))"
    eligible_params = {"eligible_ids": eligible_ids}

    async with SessionLocal() as db:
        stored_count_row = await db.execute(
            text("""
                SELECT COUNT(*)
                FROM candidate_job_recommendations cjr
                JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.hidden_at IS NULL
                  AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
            """),
            {"cid": candidate_id, "opportunity_type": opportunity_type},
        )
        stored_recommendation_count = stored_count_row.scalar() or 0

    # A free candidate only needs a new match run after exhausting every visible
    # recommendation.  Historical daily-access rows deliberately make a
    # recommendation ineligible for another free allocation, even on a later
    # calendar date.
    async with SessionLocal() as db:
        available_row = await db.execute(
            text(f"""
                SELECT COUNT(*)
                FROM candidate_job_recommendations cjr JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.hidden_at IS NULL
                  AND {eligible_clause}
                  AND {candidate_visible_where("jd")}
              AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
                  AND NOT EXISTS (
                    SELECT 1
                    FROM candidate_daily_job_access access
                    WHERE access.candidate_id = cjr.candidate_id
                      AND access.recommendation_id = cjr.id
                  )
            """),
            {
                "cid": candidate_id,
                "opportunity_type": opportunity_type,
                **eligible_params,
            },
        )
        unaccessed_visible_count = available_row.scalar() or 0

    # Generate the initial recommendation set when none exists. For an
    # existing set, preserve the established refresh behavior: only refresh a
    # free candidate when all eligible recommendations have been accessed.
    if (
        not _has_active_subscription(candidate)
        and (
            stored_recommendation_count == 0
            or (unaccessed_visible_count == 0 and bool(eligible_ids))
        )
    ):
        try:
            from candidate_job_matching_service import refresh_candidate_job_matches

            refreshed = await refresh_candidate_job_matches(
                candidate_id, candidate, SessionLocal
            )
            if refreshed:
                async with SessionLocal() as db:
                    eligible_ids = await eligible_recommendation_ids(db)
                eligible_params = {"eligible_ids": eligible_ids}
        except Exception as e:
            logger.warning(
                "[matching] On-demand matching failed for %s: %s", candidate_id, e
            )

    # The free-plan allowance controls which recommendations may be opened,
    # not how many matches the candidate can see are available.
    async with SessionLocal() as db:
        total_row = await db.execute(
            text(f"""
                SELECT COUNT(*)
                FROM candidate_job_recommendations cjr JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid AND cjr.hidden_at IS NULL
                  AND {eligible_clause}
                  AND {candidate_visible_where("jd")}
              AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
            """),
            {
                "cid": candidate_id,
                "opportunity_type": opportunity_type,
                **eligible_params,
            },
        )
        total_matching_jobs = total_row.scalar() or 0

    # Capture once so a request which happens to span midnight has one coherent
    # product-calendar date for both its claim and response.
    access_date = _product_current_date()
    limited = await _claim_daily_job_access(
        candidate_id, candidate, request_more, access_date
    )

    async with SessionLocal() as db:
        rows = await db.execute(
            text(f"""
                SELECT
                    cjr.id AS rec_id,
                    cjr.job_id,
                    cjr.match_score,
                    cjr.recommendation_rank,
                    cjr.match_reason,
                    cjr.tracked_at,
                    cjr.applied_at,
                    cjr.hidden_at,
                    cjr.viewed_at,
                    cjr.status      AS application_status,
                    cjr.agency_id   AS application_agency_id,
                    cjr.job_role    AS application_job_role,
                    jd.title,
                    jd.company_name,
                    jd.location,
                    jd.salary_range,
                    jd.employment_type,
                    jd.remote_policy,
                    jd.experience_level,
                    jd.experience_required,
                    jd.created_at,
                    jd.skills_required,
                    jd.description,
                    jd.requirements,
                    jd.skills,
                    jd.company_logo_url,
                    jd.job_url,
                    jd.opportunity_type
                FROM candidate_job_recommendations cjr
                LEFT JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.hidden_at IS NULL
                  AND {eligible_clause}
                  AND {candidate_visible_where("jd")}
                  AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
                -- Return the complete ranked list so the client can render
                -- locked placeholders.  The access predicate is projected
                -- below instead of filtering the rows out: free candidates
                -- must not receive details for rows they have not claimed.
                ORDER BY cjr.recommendation_rank ASC NULLS LAST, cjr.match_score DESC NULLS LAST
            """),
            {
                "cid": candidate_id,
                "opportunity_type": opportunity_type,
                **eligible_params,
            },
        )
        results = rows.mappings().fetchall()
    if response is not None:
        response.headers["X-Total-Matching-Jobs"] = str(total_matching_jobs)
    accessible_ids = set()
    if limited:
        async with SessionLocal() as db:
            access_rows = await db.execute(
                text("""
                SELECT recommendation_id
                FROM candidate_daily_job_access
                WHERE candidate_id = :cid AND access_date = :access_date
            """),
                {"cid": candidate_id, "access_date": access_date},
            )
            accessible_ids = {str(row[0]) for row in access_rows.fetchall()}

    def serialize_job(r):
        accessible = not limited or str(r["rec_id"]) in accessible_ids
        if not accessible:
            # Deliberately omit all job metadata.  These identifiers exist
            # only to keep the UI list stable; the locked card renders generic
            # content and cannot invoke job actions.
            return {
                "id": str(r["rec_id"]),
                "locked": True,
                "recommendation_rank": r["recommendation_rank"],
            }
        return {
            "id": str(r["rec_id"]),
            "job_id": str(r["job_id"]) if r["job_id"] else None,
            "title": r["title"] or "",
            "company": r["company_name"] or "",
            "location": r["location"] or "",
            "salary": r["salary_range"] or "",
            "salary_range": r["salary_range"] or "",
            "employment_type": r["employment_type"] or None,
            "remote_policy": r["remote_policy"] or None,
            "experience_level": r["experience_level"]
            or r["experience_required"]
            or None,
            "posted_at": r["created_at"].isoformat()
            if r["created_at"] is not None and hasattr(r["created_at"], "isoformat")
            else r["created_at"],
            "created_at": r["created_at"].isoformat()
            if r["created_at"] is not None and hasattr(r["created_at"], "isoformat")
            else r["created_at"],
            "skills_required": r["skills_required"] or r["skills"] or [],
            "description": r["description"] or "",
            "requirements": r["requirements"] or "",
            "skills": r["skills"] or [],
            "logo": r["company_logo_url"] or None,
            "match_score": float(r["match_score"])
            if r["match_score"] is not None
            else None,
            "recommendation_rank": r["recommendation_rank"],
            "match_reason": r["match_reason"],
            "tracked": r["tracked_at"] is not None,
            "applied": r["applied_at"] is not None,
            "viewed": r["viewed_at"] is not None,
            "application_status": r["application_status"],
            "job_url": r["job_url"] or None,
            "opportunity_type": _normalize_opportunity_type(r["opportunity_type"])
            or "jobs",
            "locked": False,
        }

    return [serialize_job(r) for r in results]


def _job_required_skills(
    job_skills: Any,
    skills_required: Any = None,
    description: Any = None,
    requirements: Any = None,
    structured_data: Any = None,
    job_fields: Any = None,
) -> list[str]:
    """Return only the selected job's dedicated ``skills`` column.

    Fix My Resume guidance must stay deterministic and focused. The broader
    matcher may use requirements, descriptions, and semantic signals, but the
    user-facing missing-skills list is strictly the job skills column compared
    with the candidate's canonical skills.
    """
    return _normalize_skills(job_skills)

    # Kept below for reference by callers that may pass legacy metadata; it is
    # intentionally unreachable for Fix My Resume guidance.
    declared: list[Any] = []

    # These are attributes, rather than a vocabulary of technologies: ATSes use
    # them at arbitrary nesting levels for their normalized skill payloads.
    skill_field_names = {
        "skills",
        "skill",
        "skills_required",
        "required_skills",
        "requiredskills",
        "technical_skills",
        "technicalskills",
        "key_skills",
        "keyskills",
        "technologies",
        "technology",
        "frameworks",
        "languages",
        "tools",
        "qualifications_skills",
        "normalized_skills",
    }

    def add(value: Any, *, allowed: bool = True) -> None:
        if value is None:
            return
        if isinstance(value, str):
            try:
                decoded = json.loads(value)
            except (TypeError, ValueError):
                decoded = value
            if decoded is not value:
                add(decoded, allowed=allowed)
            else:
                # Corrupt serialized ATS payloads are not a skill label.
                if allowed and not value.lstrip().startswith(("{", "[")):
                    declared.extend(_normalize_skills(value))
        elif isinstance(value, dict):
            for key, child in value.items():
                # Traverse nested normalized/ATS payloads, but only admit
                # values that live beneath an explicitly skill-shaped field.
                # A skill-shaped key may occur below arbitrary ATS wrapper
                # objects (for example job.qualification.required_skills).
                # Reaching that key authorizes its values even when its
                # parents were only containers rather than skill fields.
                child_allowed = (
                    allowed
                    or str(key).replace("-", "_").casefold() in skill_field_names
                )
                if child_allowed or isinstance(child, (dict, list, tuple, set)):
                    add(child, allowed=child_allowed)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                if isinstance(item, dict):
                    if allowed:
                        add(item.get("name") or item.get("skill") or item.get("title"))
                    else:
                        add(item, allowed=False)
                else:
                    add(item, allowed=allowed)

    # Prefer structured/declared ATS fields over inference from prose.
    add(job_skills)
    add(skills_required)
    add(structured_data, allowed=False)
    add(job_fields, allowed=False)

    # ATS/voice structured fields are often partial (for example they may
    # contain one primary language while the JD lists its framework and data
    # stores).  Add explicitly-required JD skills to those declared fields;
    # do not let a non-empty partial payload suppress the JD.  This is
    # guidance only and intentionally leaves match scoring unchanged.
    try:
        declared.extend(
            _extract_required_skills_from_jd(
                "\n".join(
                    part
                    for part in (str(requirements or ""), str(description or ""))
                    if part
                )
            )
        )
    except Exception:
        pass

    return _normalize_skills(declared)


def _candidate_profile_skills(candidate: dict) -> list[str]:
    """Collect all persisted candidate skill evidence, without mining prose."""
    parsed = _parse_raw_data(candidate.get("parsed_resume_json"))
    raw = _parse_raw_data(candidate.get("raw_data"))
    skill_keys = {
        "skills",
        "skill",
        "technical_skills",
        "key_skills",
        "competencies",
        "technologies",
        "technology",
        "tools",
        "frameworks",
        "languages",
    }
    evidence: list[Any] = [candidate.get("skills") or []]

    def collect(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for child_key, child in value.items():
                normalized_key = str(child_key).replace("-", "_").casefold()
                if normalized_key in skill_keys:
                    evidence.append(child)
                # Voice/intake data frequently nests its explicit skill fields.
                if isinstance(child, (dict, list, tuple, set)):
                    collect(child, normalized_key)

    collect(parsed)
    collect(raw)
    return _normalize_skills(evidence)


_NON_SKILL_REQUIREMENT = re.compile(
    r"\b(?:location|remote|hybrid|onsite|salary|compensation|travel|clearance|"
    r"citizenship|eligible|eligibility|authorization|visa|degree|education|bachelor|"
    r"master|phd|years? of experience|equal opportunity)\b",
    re.I,
)


def _extract_required_skills_from_jd(job_text: str) -> list[str]:
    """Extract items from explicit required/qualification portions of a JD.

    This intentionally does not scan arbitrary company/product prose.  It is a
    fallback only when the job does not supply structured skill fields.
    """
    # ATS feeds commonly store an entire rich-text JD in one database string.
    # Turn the structural HTML/Markdown delimiters into lines before looking
    # for a qualifications section; otherwise a valid section and every one
    # of its bullets are invisible to the line-based parser below.
    text_value = html.unescape(str(job_text or ""))
    # Some imports retain JSON-style line separators as literal characters.
    # Treat those exactly like physical line breaks before parsing sections.
    text_value = text_value.replace("\\n", "\n").replace("\\r", "\r")
    text_value = re.sub(
        r"</?(?:p|li|ul|ol|h[1-6]|br)\b[^>]*>", "\n", text_value, flags=re.I
    )
    text_value = re.sub(r"<[^>]+>", "", text_value)
    text_value = re.sub(r"\*\*([^*]+)\*\*", r"\n\1\n", text_value)
    text_value = re.sub(r"(?<!^)[ \t]+[*•][ \t]+", "\n", text_value)
    lines = [line.strip(" \t-•*") for line in text_value.splitlines()]
    collecting = False
    extracted: list[str] = []
    # Some ATS feeds label their explicit skill list "Competencies" instead
    # of "Requirements".  Treat that as the same authoritative JD section;
    # this is still intentionally not a scan of arbitrary role prose.
    markers = re.compile(
        "\\b(?:requirements?|required qualifications?|must[- ]"
        "have|minimum qualifications?|what you (?:need|bring)"
        "|competencies)\\b",
        re.I,
    )
    stop = re.compile(
        "\\b(?:preferred|nice to have|benefits|why join|what w"
        "e offer|about (?:us|the role)|responsibilities)\\b",
        re.I,
    )
    for line in lines:
        if not line:
            continue
        if markers.search(line):
            collecting = True
            line = re.sub(
                "^.*?(?:requirements?|required qualifications?|must[-"
                " ]have|minimum qualifications?|what you (?:need|brin"
                "g)|competencies)\\s*:?\\s*",
                "",
                line,
                flags=re.I,
            )
        elif collecting and stop.search(line):
            break
        if not collecting:
            continue
        # Preserve examples in an otherwise descriptive competency item.  For
        # example, ``relational databases (viz: PostgreSQL, SQL)`` should
        # contribute the explicitly named technologies, not the prose label.
        line = re.sub(
            r"[^,;]*\(\s*(?:e\.?g\.?|eg|viz\.?)\s*:?\s*([^)]+)\)",
            r"\1",
            line,
            flags=re.I,
        )
        for item in re.split(r"[,;•]|\band\b", line, flags=re.I):
            item = re.sub(
                "^(?:(?:strong|proven|demonstrated)\\s+)?(?:hands[- ]o"
                "n\\s+)?(?:experience|proficiency|knowledge|expertise|"
                "familiarity)\\s+(?:with|of|in\\s+(?:designing|building"
                ")\\s+|designing\\s+|building\\s+)\\s*",
                "",
                item.strip(" .:-()"),
                flags=re.I,
            )
            item = re.sub(
                r"^\d+\+?\s+years?\s+(?:of\s+)?(?:experience\s+)?(?:with|in)\s+",
                "",
                item,
                flags=re.I,
            )
            item = re.sub(r"^(?:the|a|an)\s+", "", item, flags=re.I)
            item = re.sub(
                r"\s+(?:framework|technology|platform|tool)s?$", "", item, flags=re.I
            )
            if 1 < len(item) <= 60 and not _NON_SKILL_REQUIREMENT.search(item):
                # A bullet can contain a short skill list; preserve technical
                # multi-word names while rejecting sentence-like prose.
                if len(item.split()) <= 5:
                    extracted.append(item)
    return _normalize_skills(extracted)


def _job_missing_requirements(
    job_skills: Any,
    requirements: Any,
    candidate: dict,
    experience_required: Any = None,
    *,
    skills_required: Any = None,
    description: Any = None,
    structured_data: Any = None,
    job_fields: Any = None,
) -> dict:
    """Explain selected-job gaps without altering matcher scores."""

    def clean(value: Any) -> str:
        return re.sub(r"\s+", " ", str(value or "")).strip()

    def skill_key(value: Any) -> str:
        """Return a comparison key while retaining meaningful skill symbols.

        Dots, whitespace, underscores, and hyphens are presentation variants
        for names such as ``React.js``, ``React JS``, and ``ReactJS``.  Keep
        symbols such as ``+`` and ``#`` so distinct skills (for example C++
        and C#) are not collapsed together.
        """
        return canonical_skill_key(clean(value))

    def skill_name(skill: Any) -> str:
        return clean(skill.get("name") if isinstance(skill, dict) else skill)

    # Include canonical profile skills plus the uploaded-resume/voice snapshots
    # that are actual candidate evidence but may not yet have been merged.
    # Fix My Resume compares the dedicated canonical candidate skills column
    # only; resume/voice snapshots are intentionally excluded from this list.
    current_skills = _normalize_skills(candidate.get("skills") or [])
    known = {
        skill_key(skill_name(skill))
        for skill in current_skills
        if skill_key(skill_name(skill))
    }
    missing_skills = []
    seen_job_skills = set()
    required_skills = _job_required_skills(
        job_skills,
        skills_required,
        description,
        requirements,
        structured_data,
        job_fields,
    )
    for raw_skill in required_skills:
        skill = skill_name(raw_skill)
        key = skill_key(skill)
        if skill and key and key not in known and key not in seen_job_skills:
            missing_skills.append(skill)
            seen_job_skills.add(key)
    # Requirement prose is supplied as context for confirmation; it is never added to a profile.
    requirement_text = clean(requirements)
    requirement_lines = [
        line.strip(" -•\t")
        for line in re.split(r"[\r\n]+|(?<=[.!?])\s+", requirement_text)
        if len(line.strip(" -•\t")) > 3
    ]
    # Lever and other ATS feeds can provide qualification lists only inside
    # the full JD, leaving the legacy ``requirements`` column empty.  When
    # that happens, return the same extracted requirement labels used for the
    # display-only missing-skill guidance instead of an empty companion list.
    if not requirement_lines:
        requirement_lines = required_skills
    # Experience requirements are guidance only.  They are deliberately not
    # inferred into the profile or treated as candidate-provided evidence.
    experience_requirement = clean(experience_required)
    return {
        "missing_skills": missing_skills,
        "requirements": requirement_lines[:8],
        "experience_requirement": experience_requirement or None,
    }


async def _get_job_match_improvement_row(candidate_id: str, rec_id: str) -> dict:
    """Load the selected recommendation's job context after verifying ownership."""
    async with SessionLocal() as db:
        result = await db.execute(
            text(f"""
            SELECT cjr.match_score, jd.*
            FROM candidate_job_recommendations cjr
            JOIN job_descriptions jd ON jd.id = cjr.job_id
            WHERE cjr.id = :rid AND cjr.candidate_id = :cid
              AND {candidate_visible_where("jd")}
            LIMIT 1
        """),
            {"rid": rec_id, "cid": candidate_id},
        )
        row = result.mappings().fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Recommendation not found.")
    return dict(row)


def _resume_editor_payload(candidate: dict) -> dict:
    """The editable representation of the candidate's uploaded resume.

    parsed_resume_json is the persisted parse of the uploaded file.  The
    canonical columns are used as fallbacks for older resumes that predate a
    particular parser field, so this endpoint never invents a second profile.
    """
    parsed = _parse_raw_data(candidate.get("parsed_resume_json"))
    raw = _parse_raw_data(candidate.get("raw_data"))

    def value(resume_key: str, candidate_key: str, default=""):
        return (
            candidate.get(candidate_key)
            if candidate.get(candidate_key) not in (None, "")
            else parsed.get(resume_key, default)
        )

    skills = _merge_skills(
        _merge_skills(candidate.get("skills") or [], raw.get("skills") or []),
        parsed.get("skills") or [],
    )
    work_experience = _merge_work_experience(
        _merge_work_experience(
            candidate.get("work_experience") or [], raw.get("work_experience") or []
        ),
        parsed.get("work_experience") or [],
    )
    education = _merge_education(
        _merge_education(candidate.get("education") or [], raw.get("education") or []),
        parsed.get("education") or [],
    )
    certifications = _candidate_certification_sources(candidate)
    projects = _merge_projects(
        _merge_projects(candidate.get("projects") or [], raw.get("projects") or []),
        parsed.get("projects") or [],
    )
    return {
        "name": value("name", "name"),
        "email": value("email", "email"),
        "phone": value("phone", "phone"),
        "location": value("location", "location"),
        "headline": value("headline", "current_role"),
        "bio": value("bio", "summary") or value("summary", "summary"),
        # Skills have historically been enriched after the resume was parsed
        # (chat, voice intake, etc.).  The editable document must therefore
        # start with the union, not let an old parse hide canonical skills.
        "skills": skills,
        "work_experience": work_experience,
        "education": education,
        "certifications": certifications,
        "projects": projects,
        "experience_years": value("experience_years", "experience_years", None),
    }


async def _save_resume_editor_updates(candidate_id: str, updates: dict) -> dict:
    """Synchronize one edited resume into the canonical Eve profile.

    The same values are persisted to parsed_resume_json. Skills are merged
    with the canonical list so an older parsed-resume snapshot cannot erase
    skills added elsewhere in the Eve profile.
    """
    if not isinstance(updates, dict):
        return {"updated": False, "changed": []}
    candidate = await _get_candidate_row(candidate_id)
    editable = {
        "name",
        "email",
        "phone",
        "location",
        "headline",
        "bio",
        "skills",
        "work_experience",
        "education",
        "certifications",
        "projects",
        "experience_years",
    }
    supplied = {key: value for key, value in updates.items() if key in editable}
    if not supplied:
        raise HTTPException(status_code=422, detail="No resume changes were provided.")
    parsed = _parse_raw_data(candidate.get("parsed_resume_json"))
    raw = _parse_raw_data(candidate.get("raw_data"))
    existing_values = _resume_editor_payload(candidate)
    next_values = dict(existing_values)
    next_values.update(supplied)
    for field in ("name", "email", "phone", "location", "headline", "bio"):
        next_values[field] = str(next_values.get(field) or "").strip()
    # Partial/stale editor payloads may contain null for untouched collections
    # (notably the missing-skills Save Changes flow).  Null is not a deletion
    # command; retain the complete current profile before validating/merging.
    for field in (
        "skills",
        "work_experience",
        "education",
        "certifications",
        "projects",
    ):
        if next_values.get(field) is None:
            next_values[field] = existing_values[field]
        if not isinstance(next_values.get(field), list):
            raise HTTPException(status_code=422, detail=f"{field} must be a list.")
    # Resume Editor payloads are partial or stale snapshots by design. Empty
    # collections are not deletion commands, and all supplied collections are
    # additive merges with the complete current canonical profile.
    for field, merger in (
        ("skills", _merge_skills),
        ("work_experience", _merge_work_experience),
        ("education", _merge_education),
        ("projects", _merge_projects),
    ):
        if field in supplied and supplied[field]:
            # The editor's skills list is an authoritative replacement.  A
            # stale legacy skills column must not be resurrected when the
            # editor intentionally omitted those entries.  Other collections
            # remain additive for backward-compatible partial editor payloads.
            if field == "skills":
                next_values[field] = merger([], supplied[field])
            else:
                next_values[field] = merger(existing_values[field], supplied[field])
        else:
            next_values[field] = existing_values[field]
    if "certifications" in supplied and supplied["certifications"]:
        next_values["certifications"] = _merge_certifications(
            existing_values["certifications"], supplied["certifications"]
        )
    else:
        next_values["certifications"] = existing_values["certifications"]
    next_values["skills"] = _normalize_skills(
        next_values["skills"], certifications=next_values["certifications"]
    )
    next_values["certifications"] = _normalize_certifications(
        next_values["certifications"]
    )
    next_values["projects"] = _normalize_projects(next_values["projects"])
    try:
        next_values["experience_years"] = (
            float(next_values["experience_years"])
            if next_values["experience_years"] not in (None, "")
            else None
        )
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=422, detail="experience_years must be numeric."
        ) from None
    parsed.update(
        {
            "name": next_values["name"],
            "email": next_values["email"],
            "phone": next_values["phone"],
            "location": next_values["location"],
            "headline": next_values["headline"],
            "current_role": next_values["headline"],
            "bio": next_values["bio"],
            "summary": next_values["bio"],
            "skills": next_values["skills"],
            "work_experience": next_values["work_experience"],
            "education": next_values["education"],
            "certifications": next_values["certifications"],
            "projects": next_values["projects"],
            "experience_years": next_values["experience_years"],
        }
    )
    raw["certifications"] = _merge_certifications(
        raw.get("certifications"), next_values["certifications"]
    )
    raw["projects"] = _merge_projects(raw.get("projects"), next_values["projects"])
    raw["skills"] = _normalize_skills(
        [raw.get("skills") or [], next_values["skills"]],
        certifications=raw["certifications"],
    )
    raw["work_experience"] = _merge_work_experience(
        raw.get("work_experience"), next_values["work_experience"]
    )
    raw["education"] = _merge_education(raw.get("education"), next_values["education"])
    # Persist the generated bytes through the same candidate-owned resume
    # store used by uploads and replacements.  The database record is updated
    # only after the complete file has been atomically installed.
    pdf_bytes = _build_candidate_profile_pdf(
        _resume_editor_pdf_profile(next_values, raw)
    )
    resume_dir = _candidate_storage_dir(candidate_id) / "resume"
    resume_dir.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4()}.pdf"
    updated_resume_path = (resume_dir / stored_name).resolve()
    temporary_path = updated_resume_path.with_name(
        f".{stored_name}.{uuid.uuid4().hex}.tmp"
    )
    try:
        temporary_path.write_bytes(pdf_bytes)
        os.replace(temporary_path, updated_resume_path)
    except Exception as exc:
        temporary_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=500, detail="Could not save the updated resume document."
        ) from exc
    raw["updated_resume_file_path"] = str(updated_resume_path)
    changed = [
        key for key in supplied if next_values.get(key) != existing_values.get(key)
    ]
    matching_fields = {
        "headline",
        "skills",
        "work_experience",
        "education",
        "experience_years",
        "location",
    }
    matching_changed = bool(matching_fields.intersection(changed))
    logger.info(
        (
            "[profile-integrity] candidate=%s source=resume_editor changed=%s "
            "added_only=true"
        ),
        candidate_id,
        changed,
    )
    source_filename = f"updated_resume_{uuid.uuid4().hex[:8]}.pdf"
    fingerprint = hashlib.sha256(pdf_bytes).hexdigest()
    try:
        async with SessionLocal() as db:
            try:
                await db.execute(
                    text(
                        "\n                UPDATE candidates SET name=:name, e"
                        "mail=:emai"
                        "l, phone=:phone, location=:location,\n               "
                        '   "curren'
                        't_role"=:headline, summary=:bio, skills=CAST(:skills AS json),'
                        "\n                  work_experience=CAST(:work_experi"
                        "ence AS js"
                        "on), education=CAST(:education AS json),\n           "
                        "       exp"
                        "erience_years=:experience_years, raw_data=CAST(:raw_data AS js"
                        "onb),\n                  parsed_resume_json=CAST(:par"
                        "sed_resume"
                        "_json AS jsonb), resume_file_path=:resume_file_path,"
                        "\n         "
                        "         updated_at=now(), updated_by_source='resume"
                        "_editor'\n "
                        "               WHERE id=:cid\n                "
                    ),
                    {
                        **next_values,
                        "skills": json.dumps(next_values["skills"]),
                        "work_experience": json.dumps(next_values["work_experience"]),
                        "education": json.dumps(next_values["education"]),
                        "raw_data": json.dumps(raw),
                        "parsed_resume_json": json.dumps(parsed),
                        "resume_file_path": stored_name,
                        "cid": candidate_id,
                    },
                )
                existing_resume = await db.execute(
                    text(
                        "SELECT id FROM internal_candidate_resumes WHERE cand"
                        "idate_id=:cid "
                        "LIMIT 1"
                    ),
                    {"cid": candidate_id},
                )
                if existing_resume.fetchone():
                    await db.execute(
                        text(
                            "\n                    UPDATE internal_candidate_resumes"
                            " SET source_filename=:filename, source_path=:path,\n   "
                            "                   resume_fingerprint=:fingerprint, up"
                            "dated_at=now() WHERE candidate_id=:cid\n               "
                            "     "
                        ),
                        {
                            "filename": source_filename,
                            "path": stored_name,
                            "fingerprint": fingerprint,
                            "cid": candidate_id,
                        },
                    )
                else:
                    await db.execute(
                        text(
                            "\n                    INSERT INTO internal_candidate_re"
                            "sumes\n                      (id, candidate_id, source_"
                            "filename, source_path, resume_fingerprint, created_at,"
                            " updated_at)\n                    VALUES (:id, :cid, :f"
                            "ilename, :path, :fingerprint, now(), now())\n          "
                            "          "
                        ),
                        {
                            "id": str(uuid.uuid4()),
                            "cid": candidate_id,
                            "filename": source_filename,
                            "path": stored_name,
                            "fingerprint": fingerprint,
                        },
                    )
                if matching_changed:
                    await _increment_matching_profile_revision(db, candidate_id)
                await db.commit()
            except Exception:
                await db.rollback()
                raise
    except Exception:
        # A failed metadata transaction must not leave a selectable resume.
        updated_resume_path.unlink(missing_ok=True)
        raise
    await profile_cache.invalidate(candidate_id)
    return {
        "updated": bool(changed),
        "changed": changed,
        "matching_changed": matching_changed,
    }


@api_router.get("/candidate/{candidate_id}/jobs/{rec_id}/match-improvement")
async def get_job_match_improvement(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Return only the selected job's gaps, scoped to an existing recommendation."""
    candidate = await _get_candidate_row(candidate_id)
    row = await _get_job_match_improvement_row(candidate_id, rec_id)
    # Return the canonical payload used by GET /profile so callers can refresh
    # their profile without trusting their local editor snapshot.
    gaps = _job_missing_requirements(
        row["skills"],
        row["requirements"],
        candidate,
        row["experience_required"],
        skills_required=row.get("skills_required"),
        description=row.get("description"),
        structured_data=row.get("structured_data"),
        job_fields=row,
    )
    required_skills = _job_required_skills(
        row.get("skills"),
        row.get("skills_required"),
        row.get("description"),
        row.get("requirements"),
        row.get("structured_data"),
        row,
    )
    response_payload = {
        "match_score": float(row["match_score"])
        if row["match_score"] is not None
        else None,
        "resume": _resume_editor_payload(candidate),
        "job_url": row.get("job_url") or None,
        "required_skills": required_skills,
        **gaps,
    }
    # This trace deliberately follows the UI request boundary.  It lets a
    # production report be tied to the selected recommendation, the exact DB
    # row, the extraction result, and the JSON handed back to the modal.
    logger.info(
        "match_improvement_trace=%s",
        json.dumps(
            {
                "implementation": "match-improvement-jd-competencies-v1",
                "candidate_id": candidate_id,
                "recommendation_id": rec_id,
                "selected_job_id": str(row.get("id") or ""),
                "backend_endpoint": "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "/api/candidate/{candidate_id}/jobs/{rec_id}/match-im"
                "provement",
                "job_from_db": {
                    "title": row.get("title"),
                    "skills": row.get("skills"),
                    "skills_required": row.get("skills_required"),
                    "structured_data": row.get("structured_data"),
                    "requirements": row.get("requirements"),
                    "description": row.get("description"),
                },
                "extracted_required_skills": required_skills,
                "candidate_skills": _candidate_profile_skills(candidate),
                "missing_skills": gaps["missing_skills"],
                "api_response": response_payload,
            },
            default=str,
        ),
    )
    return response_payload


@api_router.post("/candidate/{candidate_id}/jobs/{rec_id}/match-improvement")
async def improve_job_match(
    candidate_id: str,
    rec_id: str,
    request: JobMatchImprovementRequest,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    """Persist candidate-confirmed profile edits, then reuse the normal matcher."""
    guidance = await get_job_match_improvement(
        candidate_id, rec_id, authorization=authorization
    )  # ownership check; no daily-limit mutation
    job_context = await _get_job_match_improvement_row(candidate_id, rec_id)
    previous_score = guidance["match_score"]
    before = await _get_candidate_row(candidate_id)
    await _validate_resume_fix_credit_claim(
        candidate_id, before, request.fix_credit_claim_id, rec_id
    )
    proposed_skills = (
        request.profile_updates.get("skills")
        if isinstance(request.profile_updates, dict)
        else None
    )
    if isinstance(proposed_skills, list):
        existing_keys = {
            canonical_skill_key(skill) for skill in _candidate_profile_skills(before)
        }
        missing_by_key = {
            canonical_skill_key(skill): skill
            for skill in guidance.get("missing_skills", [])
        }
        confirmed_keys = {
            canonical_skill_key(skill) for skill in request.confirmed_skills
        }
        unsupported_confirmations = confirmed_keys - set(missing_by_key)
        if unsupported_confirmations:
            raise HTTPException(
                status_code=422,
                detail="Confirmed skills must come from this job's current missing-skill list.",
            )
        added_missing = {
            canonical_skill_key(skill)
            for skill in proposed_skills
            if canonical_skill_key(skill) not in existing_keys
            and canonical_skill_key(skill) in missing_by_key
        }
        if not added_missing.issubset(confirmed_keys):
            raise HTTPException(
                status_code=422,
                detail="Confirm each missing job skill before adding it to your resume.",
            )
    # Save the complete, candidate-edited uploaded-resume representation into
    # both its parsed snapshot and the canonical candidate profile.
    profile_updates = request.profile_updates
    update_result = await _save_resume_editor_updates(candidate_id, profile_updates)
    if update_result.get("matching_changed"):
        asyncio.ensure_future(_trigger_matching(candidate_id))
    candidate = await _get_candidate_row(candidate_id)
    # Re-read the canonical profile after the resume transaction commits.  This
    # is deliberately separate from parsed_resume_json so the response matches
    # GET /profile and includes canonical fields such as merged skills.
    profile = await _get_candidate_profile_payload(candidate_id)
    try:
        from candidate_job_matching_service import refresh_candidate_job_match

        await refresh_candidate_job_match(candidate_id, rec_id, candidate, SessionLocal)
    except Exception as exc:
        logger.warning(
            "[matching] Match refresh failed after candidate update for %s: %s",
            candidate_id,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="Your profile was updated, but the match could not be recalculated yet.",
        ) from exc
    async with SessionLocal() as db:
        result = await db.execute(
            text("""
            SELECT match_score FROM candidate_job_recommendations
            WHERE id = :rid AND candidate_id = :cid LIMIT 1
        """),
            {"rid": rec_id, "cid": candidate_id},
        )
        score = result.scalar()
    current_skills = {
        canonical_skill_key(skill)
        for skill in _candidate_profile_skills(before)
        if str(skill).strip()
    }
    changed_skills = [
        str(skill)
        for skill in (candidate.get("skills") or [])
        if str(skill).strip() and canonical_skill_key(skill) not in current_skills
    ]
    remaining = _job_missing_requirements(
        # Re-use the selected job's guidance rather than creating a new job or
        # substituting a recommendation from a fresh retrieval.
        job_context["skills"],
        job_context["requirements"],
        candidate,
        job_context["experience_required"],
        skills_required=job_context.get("skills_required"),
        description=job_context.get("description"),
        structured_data=job_context.get("structured_data"),
        job_fields=job_context,
    )
    return {
        "updated": bool(update_result.get("updated")),
        "previous_match_score": previous_score,
        "match_score": float(score) if score is not None else None,
        "changed_skills": changed_skills,
        "newly_added_skills": changed_skills,
        "changes": {"skills_added": changed_skills},
        "changes_applied": update_result.get("changed", []),
        "remaining_missing_skills": remaining["missing_skills"],
        "remaining_requirements": remaining["requirements"],
        # Authoritative current state for clients that keep an editor open
        # across multiple saves.
        "missing_skills": remaining["missing_skills"],
        "missing_requirements": remaining["requirements"],
        "experience_requirement": remaining["experience_requirement"],
        "required_skills": _job_required_skills(
            job_context.get("skills"),
            job_context.get("skills_required"),
            job_context.get("description"),
            job_context.get("requirements"),
            job_context.get("structured_data"),
            job_context,
        ),
        "profile": profile,
        # API is already included by the frontend client base URL.  Returning
        # an API-prefixed path here produced /api/api/... and a 404.
        "resume_download_url": f"/candidate/{candidate_id}/jobs/{rec_id}/resume/download",
    }


@api_router.get("/candidate/{candidate_id}/tracked-jobs")
async def get_tracked_jobs(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Return only jobs the candidate has explicitly tracked."""
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        rows = await db.execute(
            text(f"""
                SELECT
                    cjr.id AS rec_id,
                    cjr.job_id,
                    cjr.match_score,
                    cjr.tracked_at,
                    jd.title,
                    jd.company_name,
                    jd.location,
                    jd.salary_range,
                    jd.description,
                    jd.requirements,
                    jd.skills,
                    jd.company_logo_url
                FROM candidate_job_recommendations cjr
                LEFT JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.tracked_at IS NOT NULL
                  AND {candidate_visible_where("jd")}
                ORDER BY cjr.tracked_at DESC
            """),
            {"cid": candidate_id},
        )
        results = rows.mappings().fetchall()
    return [
        {
            "id": str(r["rec_id"]),
            "job_id": str(r["job_id"]) if r["job_id"] else None,
            "title": r["title"] or "",
            "company": r["company_name"] or "",
            "location": r["location"] or "",
            "salary": r["salary_range"] or "",
            "description": r["description"] or "",
            "logo": r["company_logo_url"] or None,
            "match_score": float(r["match_score"])
            if r["match_score"] is not None
            else None,
            "tracked": True,
        }
        for r in results
    ]


@api_router.post("/candidate/{candidate_id}/jobs/{rec_id}/track")
async def track_job(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Mark a recommendation as tracked by this candidate."""
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT id FROM candidate_job_recommendations WHERE id = :rid AND "
                "candidate_id = :cid LIMIT 1"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        if not row.fetchone():
            raise HTTPException(status_code=404, detail="Recommendation not found.")
        await db.execute(
            text(
                "UPDATE candidate_job_recommendations SET tracked_at = now() WHERE id "
                "= :rid AND candidate_id = :cid"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        await db.commit()
    return {"status": "tracked"}


@api_router.delete("/candidate/{candidate_id}/jobs/{rec_id}/track")
async def untrack_job(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Remove tracking for a recommendation."""
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT id FROM candidate_job_recommendations WHERE id = :rid AND "
                "candidate_id = :cid LIMIT 1"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        if not row.fetchone():
            raise HTTPException(status_code=404, detail="Recommendation not found.")
        await db.execute(
            text(
                "UPDATE candidate_job_recommendations SET tracked_at = NULL WHERE id "
                "= :rid AND candidate_id = :cid"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        await db.commit()
    return {"status": "untracked"}


@api_router.post("/candidate/{candidate_id}/jobs/{rec_id}/view")
async def view_job(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Mark a recommendation as viewed by this candidate."""
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT id FROM candidate_job_recommendations WHERE id = :rid AND "
                "candidate_id = :cid LIMIT 1"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        if not row.fetchone():
            raise HTTPException(status_code=404, detail="Recommendation not found.")
        await db.execute(
            text(
                "UPDATE candidate_job_recommendations SET viewed_at = "
                "COALESCE(viewed_at, now()) WHERE id = :rid AND candidate_id = :cid"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        await db.commit()
    return {"status": "viewed"}


@api_router.post("/candidate/{candidate_id}/jobs/{rec_id}/dismiss")
async def dismiss_job(
    candidate_id: str,
    rec_id: str,
    body: JobDismissRequest | None = None,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    """Hide a recommendation (Not for me)."""
    await _get_candidate_row(candidate_id)
    hidden_reason = _clean_str(body.reason) if body else ""
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT id FROM candidate_job_recommendations WHERE id = :rid AND "
                "candidate_id = :cid LIMIT 1"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        if not row.fetchone():
            raise HTTPException(status_code=404, detail="Recommendation not found.")
        await db.execute(
            text("""
                UPDATE candidate_job_recommendations
                SET hidden_at = now(),
                    hidden_reason = COALESCE(:reason, hidden_reason)
                WHERE id = :rid AND candidate_id = :cid
            """),
            {"rid": rec_id, "cid": candidate_id, "reason": hidden_reason or None},
        )
        await db.commit()
    return {"status": "dismissed"}


@api_router.post("/candidate/{candidate_id}/jobs/{rec_id}/apply")
async def apply_job(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Record application and update its timestamps, status, agency, and role on this
    recommendation row only. Never touches candidates.job_id / agency_id / stage.
    One candidate may apply to many jobs; each row is independent.
    """
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT id, job_id FROM candidate_job_recommendations WHERE id = :rid "
                "AND candidate_id = :cid LIMIT 1"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        rec = row.mappings().fetchone()
        if not rec:
            raise HTTPException(status_code=404, detail="Recommendation not found.")

        # Fetch agency_id and title from the job — never from the candidate row
        job_agency_id = None
        job_role = None
        if rec["job_id"]:
            jd_row = await db.execute(
                text(
                    "SELECT agency_id, title FROM job_descriptions WHERE id = :jid LIMIT "
                    "1"
                ),
                {"jid": str(rec["job_id"])},
            )
            jd = jd_row.mappings().fetchone()
            if jd:
                job_agency_id = str(jd["agency_id"]) if jd["agency_id"] else None
                job_role = jd["title"]

        await db.execute(
            text("""
                UPDATE candidate_job_recommendations
                SET applied_at  = COALESCE(applied_at, now()),
                    tracked_at  = COALESCE(tracked_at, now()),
                    status      = 'applied',
                    agency_id   = COALESCE(agency_id, :agency_id),
                    job_role    = COALESCE(job_role, :job_role),
                    updated_at  = now()
                WHERE id = :rid AND candidate_id = :cid
            """),
            {
                "rid": rec_id,
                "cid": candidate_id,
                "agency_id": job_agency_id,
                "job_role": job_role,
            },
        )
        await db.commit()
    return {"status": "applied"}


# ---------- Vapi browser config endpoint ----------


@api_router.get("/config/vapi")
async def get_vapi_config():
    """Return browser-safe Vapi configuration. Never exposes private keys."""
    public_key = os.environ.get("VAPI_PUBLIC_KEY", "")
    assistant_id = os.environ.get("EVE_VAPI_ASSISTANT_ID", "")
    status = vapi_configuration_status()
    if not status["VAPI_PUBLIC_KEY"] or not status["EVE_VAPI_ASSISTANT_ID"]:
        missing = [name for name, configured in status.items() if not configured]
        logging.getLogger(__name__).error(
            "Vapi browser configuration incomplete; missing=%s",
            ",".join(missing),
        )
        raise HTTPException(status_code=503, detail="Voice intake is not configured.")
    return {"publicKey": public_key, "assistantId": assistant_id}


# ---------- LinkedIn OAuth ----------

import urllib.parse  # noqa: E402

_LINKEDIN_CLIENT_ID_RAW = os.environ.get("LINKEDIN_CLIENT_ID", "")
_LINKEDIN_CLIENT_SECRET_RAW = os.environ.get("LINKEDIN_CLIENT_SECRET", "")
_LINKEDIN_REDIRECT_URI_RAW = os.environ.get("LINKEDIN_REDIRECT_URI", "")


def _has_wrapping_quotes(value: str) -> bool:
    return len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}


LINKEDIN_CLIENT_ID = _LINKEDIN_CLIENT_ID_RAW.strip()
LINKEDIN_CLIENT_SECRET = _LINKEDIN_CLIENT_SECRET_RAW.strip()
LINKEDIN_REDIRECT_URI = _LINKEDIN_REDIRECT_URI_RAW.strip()
if _has_wrapping_quotes(LINKEDIN_CLIENT_ID) or _has_wrapping_quotes(
    LINKEDIN_CLIENT_SECRET
):
    raise RuntimeError("LinkedIn OAuth credentials must not include wrapping quotes.")


FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:3000")
OAUTH_STATE_TTL_SECONDS = 10 * 60
OAUTH_EXCHANGE_TTL_SECONDS = 60


def _oauth_lookup_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _oauth_storage_error(operation: str, exc: Exception) -> HTTPException:
    logger.error(
        "OAuth transaction storage failure operation=%s exception_type=%s",
        operation,
        type(exc).__name__,
    )
    return HTTPException(
        status_code=503, detail="OAuth transaction storage is unavailable."
    )


async def _create_oauth_transaction(
    provider: str, state: str, pkce_verifier: str
) -> str:
    transaction_id = str(uuid.uuid4())
    try:
        async with SessionLocal() as db:
            await db.execute(
                text("""
                INSERT INTO oauth_transactions
                    (id, provider, state_hash, pkce_verifier, state_expires_at)
                VALUES
                    (:id, :provider, :state_hash, :pkce_verifier,
                     now() + (:ttl_seconds * interval '1 second'))
            """),
                {
                    "id": transaction_id,
                    "provider": provider,
                    "state_hash": _oauth_lookup_hash(state),
                    "pkce_verifier": pkce_verifier,
                    "ttl_seconds": OAUTH_STATE_TTL_SECONDS,
                },
            )
            await db.commit()
    except Exception as exc:
        raise _oauth_storage_error("create_state", exc) from exc
    logger.info(
        "OAuth state transaction created provider=%s transaction_id=%s ttl_seconds=%s",
        provider,
        transaction_id,
        OAUTH_STATE_TTL_SECONDS,
    )
    _schedule_oauth_cleanup()
    return transaction_id


async def _consume_oauth_transaction(
    provider: str,
    returned_state: str | None,
    stored_state: str | None,
    request_id: str | None = None,
) -> tuple[str, str]:
    request_id = request_id or str(uuid.uuid4())
    if not returned_state:
        logger.warning(
            (
                "OAuth state rejected provider=%s request_id=%s "
                "category=missing_query_state"
            ),
            provider,
            request_id,
        )
        raise HTTPException(status_code=400, detail="Invalid OAuth state.")
    if not stored_state:
        logger.warning(
            (
                "OAuth state rejected provider=%s request_id=%s "
                "category=missing_state_cookie"
            ),
            provider,
            request_id,
        )
        raise HTTPException(status_code=400, detail="Invalid OAuth state.")
    if not hmac.compare_digest(returned_state, stored_state):
        logger.warning(
            (
                "OAuth state rejected provider=%s request_id=%s "
                "category=state_cookie_mismatch"
            ),
            provider,
            request_id,
        )
        raise HTTPException(status_code=400, detail="Invalid OAuth state.")
    try:
        async with SessionLocal() as db:
            result = await db.execute(
                text("""
                UPDATE oauth_transactions
                SET state_consumed_at = now(), updated_at = now()
                WHERE provider = :provider
                  AND state_hash = :state_hash
                  AND state_consumed_at IS NULL
                  AND state_expires_at > now()
                RETURNING id, pkce_verifier
            """),
                {
                    "provider": provider,
                    "state_hash": _oauth_lookup_hash(returned_state),
                },
            )
            row = result.mappings().fetchone()
            failure_reason = None
            if not row:
                diagnostic = await db.execute(
                    text("""
                    SELECT
                        state_expires_at <= now() AS expired,
                        state_consumed_at IS NOT NULL AS already_used
                    FROM oauth_transactions
                    WHERE provider = :provider AND state_hash = :state_hash
                    LIMIT 1
                """),
                    {
                        "provider": provider,
                        "state_hash": _oauth_lookup_hash(returned_state),
                    },
                )
                diagnostic_row = diagnostic.mappings().fetchone()
                if not diagnostic_row:
                    failure_reason = "state_missing"
                elif diagnostic_row.get("already_used"):
                    failure_reason = "state_already_used"
                elif diagnostic_row.get("expired"):
                    failure_reason = "state_expired"
                else:
                    failure_reason = "state_rejected"
            await db.commit()
    except Exception as exc:
        raise _oauth_storage_error("consume_state", exc) from exc
    if not row:
        logger.warning(
            (
                "OAuth state rejected provider=%s request_id=%s transaction_id=%s "
                "category=%s"
            ),
            provider,
            request_id,
            "unknown",
            failure_reason,
        )
        raise HTTPException(status_code=400, detail="Invalid or replayed OAuth state.")
    verifier = row.get("pkce_verifier")
    if not isinstance(verifier, str) or not verifier:
        logger.warning(
            (
                "OAuth state rejected provider=%s request_id=%s "
                "category=missing_pkce_verifier"
            ),
            provider,
            request_id,
        )
        raise HTTPException(status_code=400, detail="Invalid OAuth exchange.")
    transaction_id = str(row["id"])
    logger.info(
        "OAuth state consumed provider=%s request_id=%s transaction_id=%s",
        provider,
        request_id,
        transaction_id,
    )
    return transaction_id, verifier


async def _create_oauth_exchange(transaction_id: str, payload: dict[str, Any]) -> str:
    code = secrets.token_urlsafe(32)
    try:
        async with SessionLocal() as db:
            result = await db.execute(
                text("""
                UPDATE oauth_transactions
                SET exchange_code_hash = :code_hash,
                    exchange_payload = CAST(:payload AS jsonb),
                    exchange_expires_at = now() + (:ttl_seconds * interval '1 second'),
                    updated_at = now()
                WHERE id = :transaction_id
                  AND state_consumed_at IS NOT NULL
                  AND exchange_code_hash IS NULL
                RETURNING id
            """),
                {
                    "transaction_id": transaction_id,
                    "code_hash": _oauth_lookup_hash(code),
                    "payload": json.dumps(payload),
                    "ttl_seconds": OAUTH_EXCHANGE_TTL_SECONDS,
                },
            )
            row = result.fetchone()
            await db.commit()
    except Exception as exc:
        raise _oauth_storage_error("create_exchange", exc) from exc
    if not row:
        logger.error("OAuth exchange creation rejected category=invalid_transaction")
        raise HTTPException(status_code=400, detail="Invalid OAuth exchange.")
    _schedule_oauth_cleanup()
    return code


async def _consume_oauth_exchange(exchange_code: str) -> dict[str, Any]:
    try:
        async with SessionLocal() as db:
            result = await db.execute(
                text("""
                UPDATE oauth_transactions
                SET exchange_consumed_at = now(), updated_at = now()
                WHERE exchange_code_hash = :code_hash
                  AND exchange_consumed_at IS NULL
                  AND exchange_expires_at > now()
                RETURNING exchange_payload
            """),
                {"code_hash": _oauth_lookup_hash(exchange_code)},
            )
            row = result.mappings().fetchone()
            await db.commit()
    except Exception as exc:
        raise _oauth_storage_error("consume_exchange", exc) from exc
    if not row:
        raise HTTPException(
            status_code=400, detail="Invalid or expired sign-in exchange."
        )
    payload = row.get("exchange_payload")
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=400, detail="Invalid or expired sign-in exchange."
        )
    return payload


async def _cleanup_expired_oauth_transactions() -> None:
    try:
        async with SessionLocal() as db:
            await db.execute(
                text(
                    "\n                DELETE FROM oauth_transactions\n              "
                    "  WHERE state_expires_at < now() - interval '1 hour'\n         "
                    "         AND (exchange_expires_at IS NULL OR exchange_expires_"
                    "at < now() - interval '1 hour')\n            "
                )
            )
            await db.commit()
    except Exception as exc:
        logger.warning(
            "OAuth transaction cleanup failed exception_type=%s", type(exc).__name__
        )


def _schedule_oauth_cleanup() -> None:
    try:
        asyncio.get_running_loop().create_task(_cleanup_expired_oauth_transactions())
    except RuntimeError:
        pass


def _oauth_state_cookie_name(provider: str) -> str:
    return f"{provider}_oauth_state"


def _oauth_cookie_secure() -> bool:
    return (
        _runtime_environment() in _PRODUCTION_ENVIRONMENTS
        or FRONTEND_URL.startswith("https://")
        or LINKEDIN_REDIRECT_URI.startswith("https://")
        or GOOGLE_REDIRECT_URI.startswith("https://")
    )


def _oauth_state_response(provider: str, state: str, payload: dict) -> JSONResponse:
    response = JSONResponse(payload)
    response.set_cookie(
        key=_oauth_state_cookie_name(provider),
        value=state,
        max_age=OAUTH_STATE_TTL_SECONDS,
        httponly=True,
        secure=_oauth_cookie_secure(),
        samesite="lax",
        path=f"/api/auth/{provider}",
    )
    return response


def _consume_oauth_state(response: RedirectResponse, provider: str) -> None:
    response.delete_cookie(
        key=_oauth_state_cookie_name(provider),
        path=f"/api/auth/{provider}",
        secure=_oauth_cookie_secure(),
        httponly=True,
        samesite="lax",
    )


@api_router.post("/auth/session/exchange")
async def exchange_oauth_session(exchange_code: str = Form(...)):
    return await _consume_oauth_exchange(exchange_code)


async def _find_or_create_local_candidate(email: str) -> tuple[str, bool, bool]:
    """Find an allowlisted local candidate or create a pending candidate."""
    async with SessionLocal() as db:
        result = await db.execute(
            text("""
                SELECT id, name, phone, summary, parsing_status
                FROM candidates
                WHERE lower(email) = :email
                LIMIT 1
            """),
            {"email": email},
        )
        existing = result.fetchone()
        if existing:
            if len(existing) == 1:
                return str(existing[0]), False, False
            complete = bool(
                existing[1]
                and existing[2]
                and existing[3]
                and existing[4] == "completed"
            )
            return str(existing[0]), not complete, False

        candidate_id = str(uuid.uuid4())
        await db.execute(
            text("""
                INSERT INTO candidates
                    (id, email, source, created_by_source, updated_by_source,
                     parsing_status, created_at, updated_at)
                VALUES
                    (:id, :email, 'eve', 'local_development',
                     'local_development', 'pending', now(), now())
            """),
            {"id": candidate_id, "email": email},
        )
        await db.commit()
        return candidate_id, True, True


@api_router.post("/auth/local-development")
async def local_development_login(email: str = Form(...)):
    """Issue a normal candidate session for an explicitly allowlisted dev email."""
    if _runtime_environment() not in _DEVELOPMENT_ENVIRONMENTS:
        raise HTTPException(status_code=404, detail="Not found.")

    normalized_email = email.strip().casefold()
    allowed_emails = _local_dev_auth_emails()
    if not normalized_email or normalized_email not in allowed_emails:
        raise HTTPException(
            status_code=403,
            detail="Local development login is not enabled for this email.",
        )

    candidate_id, needs_onboarding, is_first_time = await _find_or_create_local_candidate(
        normalized_email
    )
    profile = await _get_candidate_profile_payload(candidate_id)
    profile["candidate_token"] = _issue_candidate_session_token(candidate_id)
    return {
        "candidate_id": candidate_id,
        "candidate_token": profile.pop("candidate_token"),
        "profile": profile,
        "needs_onboarding": needs_onboarding,
        "is_first_time": is_first_time,
    }

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI = os.environ.get(
    "GOOGLE_REDIRECT_URI", "http://localhost:3000/auth/google/callback"
)


_LINKEDIN_TOKEN_ERROR_CATEGORIES = {
    "invalid_client",
    "invalid_client_id",
    "invalid_grant",
    "invalid_redirect_uri",
    "invalid_request",
    "unauthorized_client",
}


def _linkedin_token_error_category(response: httpx.Response) -> str:
    """Return a safe OAuth error category without logging LinkedIn's body."""
    try:
        payload = response.json()
    except (ValueError, TypeError):
        return "unexpected_response"
    category = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(category, str) and category in _LINKEDIN_TOKEN_ERROR_CATEGORIES:
        return category
    return "unexpected_response"


LINKEDIN_DISCOVERY_URL = (
    "https://www.linkedin.com/oauth/.well-known/openid-configuration"
)
LINKEDIN_EXPECTED_ISSUER = "https://www.linkedin.com/oauth"
LINKEDIN_AUTHORIZATION_ENDPOINT = "https://www.linkedin.com/oauth/v2/authorization"
LINKEDIN_TOKEN_ENDPOINT = "https://www.linkedin.com/oauth/v2/accessToken"
LINKEDIN_JWKS_URI = "https://www.linkedin.com/oauth/openid/jwks"


def _linkedin_configuration_status() -> dict[str, bool]:
    """Return presence-only diagnostics; never include credential values."""
    return {
        "client_id_configured": bool(LINKEDIN_CLIENT_ID),
        "client_secret_configured": bool(LINKEDIN_CLIENT_SECRET),
        "redirect_uri_configured": bool(LINKEDIN_REDIRECT_URI),
    }


def _log_linkedin_configuration_status(level: int, event: str) -> None:
    status = _linkedin_configuration_status()
    logger.log(
        level,
        (
            "%s client_id_configured=%s client_secret_configured=%s "
            "redirect_uri_configured=%s"
        ),
        event,
        status["client_id_configured"],
        status["client_secret_configured"],
        status["redirect_uri_configured"],
    )


def _validate_linkedin_configuration() -> None:
    if (
        not LINKEDIN_CLIENT_ID
        or not LINKEDIN_CLIENT_SECRET
        or not LINKEDIN_REDIRECT_URI
    ):
        _log_linkedin_configuration_status(
            logging.ERROR, "LinkedIn OAuth configuration incomplete"
        )
        raise HTTPException(status_code=503, detail="LinkedIn OAuth is not configured.")
    parsed = urllib.parse.urlparse(LINKEDIN_REDIRECT_URI)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.fragment:
        raise HTTPException(status_code=503, detail="LinkedIn OAuth is not configured.")
    if _runtime_environment() in _PRODUCTION_ENVIRONMENTS and parsed.scheme != "https":
        raise HTTPException(
            status_code=503, detail="LinkedIn OAuth is not configured securely."
        )


async def _exchange_linkedin_authorization_code(
    code: str, code_verifier: str | None = None
) -> dict[str, Any]:
    """Exchange one LinkedIn code while keeping credentials and error bodies private."""
    request_id = str(uuid.uuid4())
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            token_data = {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": LINKEDIN_REDIRECT_URI,
                "client_id": LINKEDIN_CLIENT_ID,
                "client_secret": LINKEDIN_CLIENT_SECRET,
            }
            # LinkedIn's confidential web OIDC flow does not use the native
            # PKCE endpoint. Keep this conditional for providers/flows that
            # explicitly bind an authorization code to a verifier.
            if code_verifier:
                token_data["code_verifier"] = code_verifier
            response = await client.post(
                LINKEDIN_TOKEN_ENDPOINT,
                data=token_data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
    except httpx.RequestError as exc:
        logger.warning(
            (
                "LinkedIn OAuth token exchange transport failure request_id=%s "
                "exception_type=%s"
            ),
            request_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=502, detail="LinkedIn token exchange failed."
        ) from exc

    if response.status_code < 200 or response.status_code >= 300:
        content_type = response.headers.get("content-type", "").lower()
        if content_type.startswith("application/json"):
            try:
                error_payload = response.json()
            except (ValueError, TypeError):
                error_payload = {}
        else:
            error_payload = {}
        if not isinstance(error_payload, dict):
            error_payload = {}
        category = _linkedin_token_error_category(response)
        logger.warning(
            (
                "LinkedIn OAuth token exchange rejected request_id=%s "
                "upstream_status=%s category=%s"
            ),
            request_id,
            response.status_code,
            category,
        )
        if category in {"invalid_client", "invalid_client_id"}:
            _log_linkedin_configuration_status(
                logging.WARNING, "LinkedIn OAuth provider rejected client credentials"
            )
        raise HTTPException(status_code=400, detail="LinkedIn token exchange failed.")

    try:
        payload = response.json()
    except (ValueError, TypeError) as exc:
        logger.warning(
            (
                "LinkedIn OAuth token exchange invalid response request_id=%s "
                "upstream_status=%s category=unexpected_response"
            ),
            request_id,
            response.status_code,
        )
        raise HTTPException(
            status_code=502, detail="LinkedIn token exchange failed."
        ) from exc
    id_token = payload.get("id_token") if isinstance(payload, dict) else None
    if not isinstance(id_token, str) or not id_token:
        logger.warning(
            (
                "LinkedIn OAuth token exchange invalid response request_id=%s "
                "upstream_status=%s category=missing_id_token"
            ),
            request_id,
            response.status_code,
        )
        raise HTTPException(status_code=502, detail="LinkedIn token exchange failed.")
    return payload


async def _validate_linkedin_id_token(id_token: str, nonce: str) -> dict[str, Any]:
    """Validate a provider-issued OIDC token without exposing it to application clients."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            discovery_response = await client.get(LINKEDIN_DISCOVERY_URL)
            discovery_response.raise_for_status()
            discovery = discovery_response.json()
            if (
                discovery.get("issuer") != LINKEDIN_EXPECTED_ISSUER
                or discovery.get("jwks_uri") != LINKEDIN_JWKS_URI
                or "RS256"
                not in discovery.get("id_token_signing_alg_values_supported", [])
            ):
                raise ValueError("untrusted_discovery_metadata")
            jwks_response = await client.get(LINKEDIN_JWKS_URI)
            jwks_response.raise_for_status()
            jwks = jwks_response.json()
        header = pyjwt.get_unverified_header(id_token)
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise ValueError("invalid_token_header")
        matching_key = next(
            key for key in jwks.get("keys", []) if key.get("kid") == header["kid"]
        )
        claims = pyjwt.decode(
            id_token,
            pyjwt.PyJWK.from_dict(matching_key).key,
            algorithms=["RS256"],
            audience=LINKEDIN_CLIENT_ID,
            issuer=LINKEDIN_EXPECTED_ISSUER,
            # LinkedIn's published discovery metadata does not advertise a
            # nonce claim. Require the claims LinkedIn documents and validate
            # nonce opportunistically when the provider returns it.
            options={"require": ["iss", "sub", "aud", "iat", "exp"]},
        )
        nonce_claim_present = "nonce" in claims
        logger.info(
            "LinkedIn ID token claims validated nonce_claim_present=%s",
            nonce_claim_present,
        )
        # LinkedIn's published OIDC contract does not list nonce in
        # claims_supported and production evidence confirms omission. State
        # remains the replay/CSRF control. If LinkedIn supplies nonce, bind it
        # to the transaction and reject any mismatch; absence is explicit and
        # must not be described as nonce validation having succeeded.
        if nonce_claim_present and not hmac.compare_digest(str(claims["nonce"]), nonce):
            raise ValueError("invalid_nonce")
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise ValueError("missing_subject")
        return claims
    except (
        httpx.HTTPError,
        ValueError,
        KeyError,
        StopIteration,
        pyjwt.PyJWTError,
    ) as exc:
        missing_claim = getattr(exc, "claim", None)
        logger.warning(
            "LinkedIn ID token validation failed exception_type=%s missing_claim=%s",
            type(exc).__name__,
            missing_claim if isinstance(missing_claim, str) else "none",
        )
        raise HTTPException(
            status_code=400, detail="LinkedIn identity validation failed."
        ) from exc


def _linkedin_profile_from_claims(claims: dict[str, Any]) -> dict[str, Any]:
    verified_email = (
        claims.get("email") if claims.get("email_verified") is True else None
    )
    return {
        "name": claims.get("name") if isinstance(claims.get("name"), str) else "",
        "email": verified_email if isinstance(verified_email, str) else None,
        "email_verified": claims.get("email_verified") is True,
        "picture": claims.get("picture")
        if isinstance(claims.get("picture"), str)
        else "",
        "linkedin_id": claims["sub"],
    }


async def _find_or_create_linkedin_candidate(
    claims: dict[str, Any],
) -> tuple[str, bool, bool]:
    """Map the stable LinkedIn subject; email is never used to merge identities."""
    subject = claims["sub"]
    profile = _linkedin_profile_from_claims(claims)
    async with SessionLocal() as db:
        existing_result = await db.execute(
            text("""
            SELECT c.id, c.name, c.phone, c.summary, c.parsing_status
            FROM oauth_identities oi
            JOIN candidates c ON c.id = oi.candidate_id
            WHERE oi.provider = 'linkedin' AND oi.provider_subject = :subject
            LIMIT 1
        """),
            {"subject": subject},
        )
        existing = existing_result.mappings().fetchone()
        if existing:
            complete = bool(
                existing["name"]
                and existing["phone"]
                and existing["summary"]
                and existing["parsing_status"] == "completed"
            )
            return str(existing["id"]), not complete, False

        candidate_id = str(uuid.uuid4())
        await db.execute(
            text("""
            INSERT INTO candidates
                (id, name, email, source, created_by_source, updated_by_source,
                 parsing_status, created_at, updated_at)
            VALUES
                (:id, :name, :email, 'eve', 'linkedin_oidc', 'linkedin_oidc',
                 'pending', now(), now())
        """),
            {
                "id": candidate_id,
                "name": profile["name"] or None,
                "email": profile["email"],
            },
        )
        identity_result = await db.execute(
            text("""
            INSERT INTO oauth_identities (id, provider, provider_subject, candidate_id)
            VALUES (:id, 'linkedin', :subject, :candidate_id)
            ON CONFLICT (provider, provider_subject) DO NOTHING
            RETURNING candidate_id
        """),
            {"id": str(uuid.uuid4()), "subject": subject, "candidate_id": candidate_id},
        )
        created = identity_result.fetchone()
        if not created:
            await db.rollback()
            winner_result = await db.execute(
                text("""
                SELECT candidate_id FROM oauth_identities
                WHERE provider = 'linkedin' AND provider_subject = :subject
            """),
                {"subject": subject},
            )
            winner = winner_result.fetchone()
            if not winner:
                raise HTTPException(
                    status_code=503, detail="Unable to establish LinkedIn identity."
                )
            # A uniqueness race can only occur while another first-login
            # transaction is creating the same pending candidate.
            return str(winner[0]), True, False
        await db.commit()
        return candidate_id, True, True


@api_router.get("/auth/linkedin/login")
async def linkedin_init():
    _validate_linkedin_configuration()
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    # This is a confidential web-client flow. Native LinkedIn PKCE uses a
    # separate authorization endpoint and is not mixed into this request.
    transaction_secret = json.dumps({"nonce": nonce})
    await _create_oauth_transaction("linkedin", state, transaction_secret)
    params = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": LINKEDIN_CLIENT_ID,
            "redirect_uri": LINKEDIN_REDIRECT_URI,
            "state": state,
            "scope": "openid profile email",
            "nonce": nonce,
        }
    )
    logger.info(
        "LinkedIn authorization request prepared nonce_parameter_sent=%s scopes=%s",
        True,
        "openid profile email",
    )
    auth_url = f"{LINKEDIN_AUTHORIZATION_ENDPOINT}?{params}"
    response = RedirectResponse(url=auth_url, status_code=302)
    response.set_cookie(
        key=_oauth_state_cookie_name("linkedin"),
        value=state,
        max_age=OAUTH_STATE_TTL_SECONDS,
        httponly=True,
        secure=_oauth_cookie_secure(),
        samesite="lax",
        path="/api/auth/linkedin",
    )
    return response


@api_router.get("/auth/linkedin/callback")
async def linkedin_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
    linkedin_oauth_state: str | None = Cookie(default=None),
):
    _validate_linkedin_configuration()
    transaction_id, transaction_secret = await _consume_oauth_transaction(
        "linkedin", state, linkedin_oauth_state
    )
    error_redirect = f"{FRONTEND_URL}/?auth_error=linkedin_cancelled"
    if error:
        logger.info(
            "LinkedIn authorization declined category=%s",
            "access_denied" if error == "access_denied" else "provider_error",
        )
        response = RedirectResponse(url=error_redirect, status_code=302)
        _consume_oauth_state(response, "linkedin")
        return response
    if not code:
        raise HTTPException(
            status_code=400, detail="LinkedIn authorization code is missing."
        )
    try:
        transaction_data = json.loads(transaction_secret)
        nonce = transaction_data["nonce"]
    except (TypeError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail="Invalid OAuth exchange.") from exc
    token_payload = await _exchange_linkedin_authorization_code(code)
    claims = await _validate_linkedin_id_token(token_payload["id_token"], nonce)
    candidate_id, needs_onboarding, is_first_time = await _find_or_create_linkedin_candidate(claims)
    profile = _linkedin_profile_from_claims(claims)

    candidate_token = (
        _issue_candidate_session_token(candidate_id) if candidate_id else ""
    )
    exchange_code = await _create_oauth_exchange(
        transaction_id,
        {
            "candidate_id": candidate_id,
            "candidate_token": candidate_token,
            "profile": profile,
            "needs_onboarding": needs_onboarding,
            "is_first_time": is_first_time,
        },
    )
    if candidate_id and not needs_onboarding:
        redirect_url = (
            f"{FRONTEND_URL}/?exchange_code={urllib.parse.quote(exchange_code)}"
        )
    elif candidate_id and needs_onboarding:
        redirect_url = (
            f"{FRONTEND_URL}/?exchange_code={urllib.parse.quote(exchange_code)}"
        )
    else:
        redirect_url = (
            f"{FRONTEND_URL}/?exchange_code={urllib.parse.quote(exchange_code)}"
        )

    response = RedirectResponse(url=redirect_url, status_code=302)
    _consume_oauth_state(response, "linkedin")
    return response


# ---------- Google OAuth ----------


def _google_profile_from_userinfo(userinfo: Any) -> dict[str, Any]:
    if not isinstance(userinfo, dict):
        raise HTTPException(
            status_code=400, detail="Google identity response is invalid."
        )
    subject = userinfo.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        raise HTTPException(
            status_code=400, detail="Google identity response is invalid."
        )
    email_verified = userinfo.get("email_verified") is True
    raw_email = userinfo.get("email")
    verified_email = (
        raw_email.strip()
        if email_verified and isinstance(raw_email, str) and raw_email.strip()
        else None
    )
    return {
        "name": userinfo.get("name") if isinstance(userinfo.get("name"), str) else "",
        "email": verified_email,
        "email_verified": email_verified,
        "picture": userinfo.get("picture")
        if isinstance(userinfo.get("picture"), str)
        else "",
        "google_id": subject.strip(),
    }


async def _resolve_google_identity(
    profile: dict[str, Any],
) -> tuple[str | None, bool, bool]:
    """Resolve returning users by stable Google subject only.

    An unmapped subject always follows the new-registration path when the
    profile contains a verified email. Email equality is deliberately not
    consulted for account selection or recovery decisions.
    """
    async with SessionLocal() as db:
        identity_result = await db.execute(
            text("""
            SELECT c.id, c.name, c.phone, c.summary, c.parsing_status
            FROM oauth_identities oi
            JOIN candidates c ON c.id = oi.candidate_id
            WHERE oi.provider = 'google' AND oi.provider_subject = :subject
            LIMIT 1
        """),
            {"subject": profile["google_id"]},
        )
        existing = identity_result.mappings().fetchone()
        if existing:
            complete = bool(
                existing["name"]
                and existing["phone"]
                and existing["summary"]
                and existing["parsing_status"] == "completed"
            )
            return str(existing["id"]), not complete, False

        if not profile.get("email"):
            return None, False, False

        candidate_id = str(uuid.uuid4())
        await db.execute(
            text("""
                INSERT INTO candidates
                    (id, name, email, source, created_by_source, updated_by_source,
                     parsing_status, created_at, updated_at)
                VALUES
                    (:id, :name, :email, 'eve', 'google_oidc', 'google_oidc',
                     'pending', now(), now())
            """),
            {
                "id": candidate_id,
                "name": profile.get("name") or None,
                "email": profile["email"],
            },
        )
        resolved_id, created = await _create_google_identity_or_resolve_winner(
            db,
            candidate_id=candidate_id,
            subject=profile["google_id"],
            verified_email=profile["email"],
        )
        await db.commit()
        return resolved_id, True, created


@api_router.get("/auth/google/init")
async def google_init(redirect: bool = True):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="Google OAuth is not configured.")
    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    await _create_oauth_transaction("google", state, code_verifier)
    params = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": GOOGLE_CLIENT_ID,
            "redirect_uri": GOOGLE_REDIRECT_URI,
            "state": state,
            "scope": "openid profile email",
            "access_type": "online",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{params}"
    if redirect:
        response = RedirectResponse(url=auth_url, status_code=302)
        response.set_cookie(
            key=_oauth_state_cookie_name("google"),
            value=state,
            max_age=OAUTH_STATE_TTL_SECONDS,
            httponly=True,
            secure=_oauth_cookie_secure(),
            samesite="lax",
            path="/api/auth/google",
        )
        return response
    return _oauth_state_response(
        "google", state, {"auth_url": auth_url, "state": state}
    )


@api_router.get("/auth/google/callback")
async def google_callback(
    code: str,
    state: str | None = None,
    google_oauth_state: str | None = Cookie(default=None),
):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="Google OAuth is not configured.")
    transaction_id, code_verifier = await _consume_oauth_transaction(
        "google", state, google_oauth_state
    )

    async with httpx.AsyncClient() as client:
        token_resp = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": GOOGLE_REDIRECT_URI,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "code_verifier": code_verifier,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if token_resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Google token exchange failed.")
        try:
            token_payload = token_resp.json()
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=400, detail="Google token exchange failed."
            ) from exc
        access_token = (
            token_payload.get("access_token")
            if isinstance(token_payload, dict)
            else None
        )
        if not isinstance(access_token, str) or not access_token:
            raise HTTPException(status_code=400, detail="Google token exchange failed.")

        userinfo_resp = await client.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if userinfo_resp.status_code != 200:
            raise HTTPException(
                status_code=400, detail="Failed to fetch Google profile."
            )
        try:
            userinfo = userinfo_resp.json()
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=400, detail="Google identity response is invalid."
            ) from exc

    profile = _google_profile_from_userinfo(userinfo)
    candidate_id, candidate_needs_onboarding, is_first_time = await _resolve_google_identity(profile)
    registration_blocked = (
        not candidate_id
        and not candidate_needs_onboarding
        and not profile.get("email")
    )
    needs_onboarding = (
        candidate_needs_onboarding
        and not registration_blocked
    )
    account_linking_required = False

    test_email = os.environ.get("TEST_CANDIDATE_EMAIL", "").strip()
    if (
        test_email
        and (profile.get("email") or "").strip().lower() == test_email.lower()
    ):
        needs_onboarding = True

    candidate_token = (
        _issue_candidate_session_token(candidate_id) if candidate_id else ""
    )
    google_registration_token = ""
    if needs_onboarding and profile.get("email"):
        google_registration_token = _issue_google_registration_token(
            profile["google_id"], profile["email"]
        )
    exchange_code = await _create_oauth_exchange(
        transaction_id,
        {
            "candidate_id": candidate_id,
            "candidate_token": candidate_token,
            "profile": profile,
            "needs_onboarding": needs_onboarding,
            "is_first_time": is_first_time,
            "google_registration_token": google_registration_token,
            "account_linking_required": account_linking_required,
            "google_registration_blocked": registration_blocked,
        },
    )
    if candidate_id and not needs_onboarding:
        redirect_url = (
            f"{FRONTEND_URL}/?exchange_code={urllib.parse.quote(exchange_code)}"
        )
    elif candidate_id and needs_onboarding:
        redirect_url = (
            f"{FRONTEND_URL}/?exchange_code={urllib.parse.quote(exchange_code)}"
        )
    else:
        redirect_url = (
            f"{FRONTEND_URL}/?exchange_code={urllib.parse.quote(exchange_code)}"
        )

    response = RedirectResponse(url=redirect_url, status_code=302)
    _consume_oauth_state(response, "google")
    return response


# ---------- Service-to-service auth ----------

# Adam → Eve: Adam must present this token
EVE_INTERNAL_TOKEN = os.environ.get("EVE_INTERNAL_TOKEN", "")
# Eve → Adam: Eve presents this token when calling Adam
ADAM_INTERNAL_TOKEN = os.environ.get("ADAM_INTERNAL_TOKEN", "")


def _verify_eve_token(authorization: str = "") -> None:
    """Verify inbound requests from Adam (Adam → Eve direction)."""
    if not EVE_INTERNAL_TOKEN:
        raise HTTPException(status_code=503, detail="EVE_INTERNAL_TOKEN not configured")
    if (
        not authorization.startswith("Bearer ")
        or authorization[7:] != EVE_INTERNAL_TOKEN
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


# ---------- Adam → Eve: candidate notification (slot booking / second round) ----------


class CandidateNotificationIn(BaseModel):
    event_id: str
    candidate_id: str
    job_id: str
    agency_id: str
    notification_type: Literal["interview_slot_booking", "second_round_invite"]
    title: str
    message: str
    booking_url: str | None = None
    expires_at: str | None = None
    round_name: str | None = None
    scheduled_at: str | None = None
    meeting_url: str | None = None
    location: str | None = None
    instructions: str | None = None


@api_router.post("/internal/candidate-notification", status_code=201)
async def internal_candidate_notification(
    body: CandidateNotificationIn,
    authorization: str | None = Header(default=None),
):
    """
    Adam → Eve: create a candidate-facing notification for slot booking or second round.
    Idempotent on event_id.
    """
    _verify_eve_token(authorization or "")

    async with SessionLocal() as db:
        # Idempotency check
        existing = await db.execute(
            text(
                "SELECT id FROM candidate_activity_feed WHERE event_id = :eid LIMIT 1"
            ),
            {"eid": body.event_id},
        )
        row = existing.fetchone()
        if row:
            return {"status": "duplicate", "notification_id": str(row[0])}

        # Validate candidate
        cand = await db.execute(
            text("SELECT id FROM candidates WHERE id = :cid LIMIT 1"),
            {"cid": body.candidate_id},
        )
        if not cand.fetchone():
            raise HTTPException(status_code=404, detail="candidate not found")

        # Validate job
        job = await db.execute(
            text("SELECT id, agency_id FROM job_descriptions WHERE id = :jid LIMIT 1"),
            {"jid": body.job_id},
        )
        job_row = job.mappings().fetchone()
        if not job_row:
            raise HTTPException(status_code=404, detail="job not found")

        # Validate agency
        agency = await db.execute(
            text("SELECT id FROM agencies WHERE id = :aid LIMIT 1"),
            {"aid": body.agency_id},
        )
        if not agency.fetchone():
            raise HTTPException(status_code=404, detail="agency not found")

        # Validate job belongs to agency
        if str(job_row["agency_id"]) != str(body.agency_id):
            raise HTTPException(status_code=422, detail="job does not belong to agency")

        # Build type-specific metadata
        if body.notification_type == "interview_slot_booking":
            metadata = {
                k: v
                for k, v in {
                    "booking_url": body.booking_url,
                    "expires_at": body.expires_at,
                }.items()
                if v is not None
            }
        else:
            metadata = {
                k: v
                for k, v in {
                    "round_name": body.round_name,
                    "scheduled_at": body.scheduled_at,
                    "meeting_url": body.meeting_url,
                    "location": body.location,
                    "instructions": body.instructions,
                }.items()
                if v is not None
            }

        notif_id = str(uuid.uuid4())
        await db.execute(
            text("""
                INSERT INTO candidate_activity_feed
                    (id, candidate_id, activity_type, title, description,
                     metadata, is_read, event_id, created_at)
                VALUES
                    (:id, :cid, :atype, :title, :desc,
                     CAST(:meta AS jsonb), FALSE, :eid, now())
            """),
            {
                "id": notif_id,
                "cid": body.candidate_id,
                "atype": body.notification_type,
                "title": body.title,
                "desc": body.message,
                "meta": json.dumps(metadata),
                "eid": body.event_id,
            },
        )
        await db.commit()

    logger.info(
        "[internal] candidate-notification created id=%s type=%s",
        notif_id,
        body.notification_type,
    )
    return {"status": "created", "notification_id": notif_id}


@api_router.get("/candidate/{candidate_id}/notifications")
async def get_candidate_notifications(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Return candidate_activity_feed entries for this candidate, newest first."""
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        rows = await db.execute(
            text(
                "\n                SELECT id, activity_type, title, description,"
                " metadata, is_read, event_id, created_at\n                FROM "
                "candidate_activity_feed\n                WHERE candidate_id = :"
                "cid\n                ORDER BY created_at DESC\n            "
            ),
            {"cid": candidate_id},
        )
        results = rows.mappings().fetchall()
    return [
        {
            "id": str(r["id"]),
            "activity_type": r["activity_type"],
            "title": r["title"],
            "description": r["description"],
            "metadata": r["metadata"] or {},
            "is_read": r["is_read"],
            "event_id": str(r["event_id"]) if r["event_id"] else None,
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in results
    ]


@api_router.post("/candidate/{candidate_id}/notifications/{notif_id}/read")
async def mark_notification_read(
    candidate_id: str, notif_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Mark a candidate_activity_feed entry as read."""
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        result = await db.execute(
            text(
                "SELECT id FROM candidate_activity_feed WHERE id = :nid AND "
                "candidate_id = :cid LIMIT 1"
            ),
            {"nid": notif_id, "cid": candidate_id},
        )
        if not result.fetchone():
            raise HTTPException(status_code=404, detail="notification not found")
        await db.execute(
            text(
                "UPDATE candidate_activity_feed SET is_read = TRUE WHERE id = :nid "
                "AND candidate_id = :cid"
            ),
            {"nid": notif_id, "cid": candidate_id},
        )
        await db.commit()
    return {"status": "ok"}


# ---------- Adam → Eve: recruiter interest ----------


class RecruiterInterestIn(BaseModel):
    adam_event_id: str  # UUID — idempotency key from Adam
    candidate_id: str  # candidates.id UUID
    job_id: str  # job_descriptions.id UUID
    agency_id: str  # agencies.id UUID
    recruiter_user_id: str | None = None
    recruiter_message: str | None = None


@api_router.post("/internal/recruiter-interest", status_code=201)
async def internal_recruiter_interest(
    body: RecruiterInterestIn,
    authorization: str | None = Header(default=None),
):
    """
    Adam → Eve: notify Eve that a recruiter is interested in a candidate.
    Validates candidate/job/agency existence and their relationship.
    Idempotent on adam_event_id.
    """
    _verify_eve_token(authorization or "")

    async with SessionLocal() as db:
        # Idempotency check first (cheap)
        existing = await db.execute(
            text(
                "SELECT id FROM recruiter_interest_requests WHERE adam_event_id = "
                ":eid LIMIT 1"
            ),
            {"eid": body.adam_event_id},
        )
        row = existing.fetchone()
        if row:
            return {"status": "duplicate", "rir_id": str(row[0])}

        # Validate candidate exists
        cand = await db.execute(
            text("SELECT id FROM candidates WHERE id = :cid LIMIT 1"),
            {"cid": body.candidate_id},
        )
        if not cand.fetchone():
            raise HTTPException(status_code=404, detail="candidate not found")

        # Validate job exists
        job = await db.execute(
            text("SELECT id, agency_id FROM job_descriptions WHERE id = :jid LIMIT 1"),
            {"jid": body.job_id},
        )
        job_row = job.mappings().fetchone()
        if not job_row:
            raise HTTPException(status_code=404, detail="job not found")

        # Validate agency exists
        agency = await db.execute(
            text("SELECT id FROM agencies WHERE id = :aid LIMIT 1"),
            {"aid": body.agency_id},
        )
        if not agency.fetchone():
            raise HTTPException(status_code=404, detail="agency not found")

        # Validate job belongs to agency
        if str(job_row["agency_id"]) != str(body.agency_id):
            raise HTTPException(status_code=422, detail="job does not belong to agency")

        rir_id = str(uuid.uuid4())
        await db.execute(
            text("""
                INSERT INTO recruiter_interest_requests
                    (id, candidate_id, job_id, agency_id, recruiter_user_id,
                     recruiter_message, request_status, adam_event_id,
                     recruiter_requested_at, created_at, updated_at)
                VALUES
                    (:id, :cid, :jid, :aid, :ruid,
                     :msg, 'pending', :eid,
                     now(), now(), now())
            """),
            {
                "id": rir_id,
                "cid": body.candidate_id,
                "jid": body.job_id,
                "aid": body.agency_id,
                "ruid": body.recruiter_user_id,
                "msg": body.recruiter_message,
                "eid": body.adam_event_id,
            },
        )
        await db.commit()

    logger.info(
        "[internal] recruiter-interest created rir_id=%s adam_event_id=%s",
        rir_id,
        body.adam_event_id,
    )
    return {"status": "created", "rir_id": rir_id}


# ---------- Eve → Adam: candidate response ----------

ADAM_URL = os.environ.get(
    "ADAM_INTERNAL_URL", os.environ.get("DASHBOARD_INTERNAL_URL", "")
).rstrip("/")

# Retry schedule in seconds: attempts 1-5
_RETRY_DELAYS = [10, 30, 120, 600, 1800]
_MAX_ATTEMPTS = 5
_RECOMMENDATION_RETRY_DELAYS = [30, 60, 120, 300, 900, 1800]
_RECOMMENDATION_RETRY_MAX_ATTEMPTS = len(_RECOMMENDATION_RETRY_DELAYS)
_RECOMMENDATION_RETRY_CLAIM_TIMEOUT_SECONDS = 300


async def _schedule_recommendation_refresh_retry(
    candidate_id: str,
    target_revision: int,
    error: str | None = None,
    *,
    immediate: bool = False,
    delay_seconds: int | None = None,
) -> None:
    """Upsert one durable retry row, superseding older target revisions."""
    delay = 0 if immediate else (
        _RECOMMENDATION_RETRY_DELAYS[0] if delay_seconds is None else delay_seconds
    )
    async with SessionLocal() as db:
        await db.execute(
            text("""
                INSERT INTO candidate_recommendation_refresh_retries
                    (candidate_id, target_revision, status, attempt_count,
                     next_retry_at, last_error, updated_at)
                VALUES
                    (:cid, :revision, 'pending', 0,
                     now() + :delay * interval '1 second', :error, now())
                ON CONFLICT (candidate_id) DO UPDATE
                SET target_revision = EXCLUDED.target_revision,
                    status = CASE
                        WHEN candidate_recommendation_refresh_retries.target_revision
                             < EXCLUDED.target_revision THEN 'pending'
                        ELSE candidate_recommendation_refresh_retries.status
                    END,
                    attempt_count = CASE
                        WHEN candidate_recommendation_refresh_retries.target_revision
                             < EXCLUDED.target_revision THEN 0
                        ELSE candidate_recommendation_refresh_retries.attempt_count
                    END,
                    next_retry_at = CASE
                        WHEN candidate_recommendation_refresh_retries.target_revision
                             < EXCLUDED.target_revision
                        THEN EXCLUDED.next_retry_at
                        ELSE candidate_recommendation_refresh_retries.next_retry_at
                    END,
                    last_error = CASE
                        WHEN candidate_recommendation_refresh_retries.target_revision
                             <= EXCLUDED.target_revision
                        THEN EXCLUDED.last_error
                        ELSE candidate_recommendation_refresh_retries.last_error
                    END,
                    updated_at = now(),
                    completed_at = CASE
                        WHEN candidate_recommendation_refresh_retries.target_revision
                             < EXCLUDED.target_revision THEN NULL
                        ELSE candidate_recommendation_refresh_retries.completed_at
                    END
            """),
            {"cid": candidate_id, "revision": target_revision, "delay": delay, "error": error},
        )
        await db.commit()


async def _claim_due_recommendation_refreshes(limit: int = 20) -> list[dict[str, Any]]:
    """Claim due rows durably; stale running claims are reclaimable."""
    claim_token = str(uuid.uuid4())
    async with SessionLocal() as db:
        result = await db.execute(
            text("""
                WITH due AS (
                    SELECT candidate_id
                    FROM candidate_recommendation_refresh_retries
                    WHERE (status = 'pending' AND next_retry_at <= now())
                       OR (status = 'running' AND claimed_at <
                           now() - (:timeout * interval '1 second'))
                    ORDER BY next_retry_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT :limit
                )
                UPDATE candidate_recommendation_refresh_retries retry
                SET status = 'running', claim_token = CAST(:token AS uuid),
                    claimed_at = now(), updated_at = now()
                FROM due
                WHERE retry.candidate_id = due.candidate_id
                RETURNING retry.candidate_id, retry.target_revision,
                          retry.attempt_count, retry.claim_token
            """),
            {"timeout": _RECOMMENDATION_RETRY_CLAIM_TIMEOUT_SECONDS, "limit": limit, "token": claim_token},
        )
        rows = [dict(row) for row in result.mappings().all()]
        await db.commit()
        return rows


async def _complete_recommendation_refresh_retry(
    candidate_id: str, target_revision: int, claim_token: str
) -> None:
    async with SessionLocal() as db:
        await db.execute(
            text("""
                UPDATE candidate_recommendation_refresh_retries
                SET status = 'succeeded', completed_at = now(),
                    last_error = NULL, updated_at = now()
                WHERE candidate_id = :cid AND target_revision = :revision
                  AND (
                      status = 'pending'
                      OR (status = 'running'
                          AND claim_token = CAST(:token AS uuid))
                  )
            """),
            {"cid": candidate_id, "revision": target_revision, "token": claim_token},
        )
        await db.commit()


async def _reschedule_contention_retry(
    candidate_id: str, target_revision: int, delay_seconds: int = 5
) -> None:
    """Retry lease contention without consuming a refresh failure attempt."""
    async with SessionLocal() as db:
        await db.execute(
            text("""
                UPDATE candidate_recommendation_refresh_retries
                SET status = 'pending', next_retry_at = now() + :delay * interval '1 second',
                    updated_at = now()
                WHERE candidate_id = :cid AND target_revision = :revision
                  AND status = 'running'
            """),
            {"cid": candidate_id, "revision": target_revision, "delay": delay_seconds},
        )
        await db.commit()


async def _fail_recommendation_refresh_retry(
    candidate_id: str,
    target_revision: int,
    attempt_count: int,
    claim_token: str,
    error: str,
) -> None:
    permanent = attempt_count >= _RECOMMENDATION_RETRY_MAX_ATTEMPTS
    delay = _RECOMMENDATION_RETRY_DELAYS[min(attempt_count, len(_RECOMMENDATION_RETRY_DELAYS) - 1)]
    async with SessionLocal() as db:
        await db.execute(
            text("""
                UPDATE candidate_recommendation_refresh_retries
                SET status = :status,
                    attempt_count = :attempts,
                    next_retry_at = now() + :delay * interval '1 second',
                    last_error = :error, updated_at = now()
                WHERE candidate_id = :cid AND target_revision = :revision
                  AND status = 'running' AND claim_token = CAST(:token AS uuid)
            """),
            {"status": "failed" if permanent else "pending", "attempts": attempt_count,
             "delay": delay, "error": error, "cid": candidate_id,
             "revision": target_revision, "token": claim_token},
        )
        await db.commit()
    if permanent:
        logger.error(
            "[matching-retry] permanently failed candidate=%s revision=%s attempts=%s error=%s",
            candidate_id, target_revision, attempt_count, error,
        )


class CandidateResponseIn(BaseModel):
    eve_event_id: str  # UUID — idempotency key from Eve
    adam_event_id: str  # original Adam event UUID
    candidate_id: str  # candidates.id UUID
    job_id: str  # job_descriptions.id UUID
    agency_id: str  # agencies.id UUID
    response: Literal["interested", "not_interested"]


@api_router.post("/internal/candidate-response", status_code=200)
async def internal_candidate_response(
    body: CandidateResponseIn,
    authorization: str | None = Header(default=None),
):
    """
    Internal: enqueue a candidate response for delivery to Adam.
    Idempotent on eve_event_id.
    """
    _verify_eve_token(authorization or "")

    async with SessionLocal() as db:
        # Idempotency check
        existing = await db.execute(
            text(
                "SELECT id, status FROM eve_outbound_events WHERE eve_event_id = :eid "
                "LIMIT 1"
            ),
            {"eid": body.eve_event_id},
        )
        row = existing.mappings().fetchone()
        if row:
            return {"status": "duplicate", "delivery_status": row["status"]}

        # Validate candidate
        cand = await db.execute(
            text("SELECT id FROM candidates WHERE id = :cid LIMIT 1"),
            {"cid": body.candidate_id},
        )
        if not cand.fetchone():
            raise HTTPException(status_code=404, detail="candidate not found")

        # Validate job
        job = await db.execute(
            text("SELECT id, agency_id FROM job_descriptions WHERE id = :jid LIMIT 1"),
            {"jid": body.job_id},
        )
        job_row = job.mappings().fetchone()
        if not job_row:
            raise HTTPException(status_code=404, detail="job not found")

        # Validate agency
        agency = await db.execute(
            text("SELECT id FROM agencies WHERE id = :aid LIMIT 1"),
            {"aid": body.agency_id},
        )
        if not agency.fetchone():
            raise HTTPException(status_code=404, detail="agency not found")

        # Validate job/agency relationship
        if str(job_row["agency_id"]) != str(body.agency_id):
            raise HTTPException(status_code=422, detail="job does not belong to agency")

        # Create outbound event (pending)
        await db.execute(
            text("""
                INSERT INTO eve_outbound_events
                    (eve_event_id, adam_event_id, candidate_id, job_id, agency_id,
                     response, status, attempt_count, next_retry_at, created_at)
                VALUES
                    (:eid, :aeid, :cid, :jid, :aid,
                     :resp, 'pending', 0, now(), now())
            """),
            {
                "eid": body.eve_event_id,
                "aeid": body.adam_event_id,
                "cid": body.candidate_id,
                "jid": body.job_id,
                "aid": body.agency_id,
                "resp": body.response,
            },
        )
        await db.commit()

    # Attempt immediate delivery
    await _attempt_delivery(body.eve_event_id)
    return {"status": "accepted"}


async def _attempt_delivery(eve_event_id: str) -> bool:
    """Try to deliver one outbound event to Adam. Returns True on success."""
    if not ADAM_URL or not ADAM_INTERNAL_TOKEN:
        logger.warning("[retry] ADAM_URL or ADAM_INTERNAL_TOKEN not configured")
        return False

    async with SessionLocal() as db:
        row = await db.execute(
            text("""
                SELECT eve_event_id, adam_event_id, candidate_id, job_id, agency_id,
                       response, attempt_count
                FROM eve_outbound_events
                WHERE eve_event_id = :eid
                LIMIT 1
            """),
            {"eid": eve_event_id},
        )
        event = row.mappings().fetchone()
        if not event:
            return False

    payload = {
        "eve_event_id": str(event["eve_event_id"]),
        "adam_event_id": str(event["adam_event_id"]),
        "candidate_id": str(event["candidate_id"]),
        "job_id": str(event["job_id"]),
        "agency_id": str(event["agency_id"]),
        "response": event["response"],
    }
    headers = {"Authorization": f"Bearer {ADAM_INTERNAL_TOKEN}"}
    new_attempt = event["attempt_count"] + 1

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"{ADAM_URL}/api/internal/candidate-response",
                json=payload,
                headers=headers,
            )
        if r.status_code in (200, 201, 409):
            async with SessionLocal() as db:
                await db.execute(
                    text("""
                        UPDATE eve_outbound_events
                        SET status = 'delivered', attempt_count = :ac,
                            delivered_at = now(), last_error = NULL
                        WHERE eve_event_id = :eid
                    """),
                    {"ac": new_attempt, "eid": eve_event_id},
                )
                await db.commit()
            logger.info(
                "[delivery] delivered eve_event_id=%s attempt=%d",
                eve_event_id,
                new_attempt,
            )
            return True
        error = f"HTTP {r.status_code}"
    except Exception as e:
        error = str(e)

    # Delivery failed — schedule next retry or mark failed
    if new_attempt >= _MAX_ATTEMPTS:
        async with SessionLocal() as db:
            await db.execute(
                text("""
                    UPDATE eve_outbound_events
                    SET status = 'failed', attempt_count = :ac, last_error = :err
                    WHERE eve_event_id = :eid
                """),
                {"ac": new_attempt, "err": error, "eid": eve_event_id},
            )
            await db.commit()
        logger.error(
            "[delivery] permanently failed eve_event_id=%s after %d attempts: %s",
            eve_event_id,
            new_attempt,
            error,
        )
    else:
        delay = (
            _RETRY_DELAYS[new_attempt - 1]
            if new_attempt - 1 < len(_RETRY_DELAYS)
            else _RETRY_DELAYS[-1]
        )
        async with SessionLocal() as db:
            await db.execute(
                text("""
                    UPDATE eve_outbound_events
                    SET attempt_count = :ac, last_error = :err,
                        next_retry_at = now() + :delay * interval '1 second'
                    WHERE eve_event_id = :eid
                """),
                {"ac": new_attempt, "err": error, "delay": delay, "eid": eve_event_id},
            )
            await db.commit()
        logger.warning(
            "[delivery] failed eve_event_id=%s attempt=%d next_retry_in=%ds error=%s",
            eve_event_id,
            new_attempt,
            delay,
            error,
        )
    return False


async def _retry_worker() -> None:
    """Retry outbound events and durable recommendation refreshes."""
    logger.info("[retry] worker started")
    while True:
        # Outbound delivery and recommendation refresh retries intentionally
        # have independent failure domains. A database/provider failure in one
        # subsystem must not suppress the other subsystem for this iteration.
        try:
            async with SessionLocal() as db:
                rows = await db.execute(
                    text("""
                        SELECT eve_event_id FROM eve_outbound_events
                        WHERE status = 'pending'
                          AND next_retry_at <= now()
                          AND attempt_count < :max_attempts
                        ORDER BY next_retry_at
                        LIMIT 50
                    """),
                    {"max_attempts": _MAX_ATTEMPTS},
                )
                due = [str(r[0]) for r in rows.fetchall()]

            for eid in due:
                await _attempt_delivery(eid)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[retry] outbound event worker error: %s", e)

        try:
            for retry in await _claim_due_recommendation_refreshes():
                candidate_id = str(retry["candidate_id"])
                target_revision = int(retry["target_revision"])
                attempt_count = int(retry["attempt_count"]) + 1
                claim_token = str(retry["claim_token"])
                try:
                    candidate = await _get_candidate_row(candidate_id)
                    current_revision = int(
                        candidate.get("matching_profile_revision") or 0
                    )
                    if current_revision != target_revision:
                        await _schedule_recommendation_refresh_retry(
                            candidate_id,
                            current_revision,
                            "superseded_by_newer_revision",
                            immediate=True,
                        )
                        await _complete_recommendation_refresh_retry(
                            candidate_id, target_revision, claim_token
                        )
                        continue
                    refreshed = await _trigger_matching(candidate_id)
                    if refreshed:
                        await _complete_recommendation_refresh_retry(
                            candidate_id, target_revision, claim_token
                        )
                    elif refreshed is None:
                        await _reschedule_contention_retry(
                            candidate_id, target_revision
                        )
                    else:
                        await _fail_recommendation_refresh_retry(
                            candidate_id,
                            target_revision,
                            attempt_count,
                            claim_token,
                            "refresh_not_completed",
                        )
                except Exception as exc:
                    await _fail_recommendation_refresh_retry(
                        candidate_id,
                        target_revision,
                        attempt_count,
                        claim_token,
                        type(exc).__name__,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[retry] recommendation refresh worker error: %s", e)

        await asyncio.sleep(5)


# ---------- Test candidate reset (dev/testing only) ----------

TEST_CANDIDATE_EMAIL = os.environ.get("TEST_CANDIDATE_EMAIL", "")
TEST_RESET_SECRET = os.environ.get("TEST_RESET_SECRET", "")


@app.post("/internal/test/reset-candidate")
async def reset_test_candidate(
    authorization: str | None = Header(default=None),
):
    """
    Dev/testing only. Resets the configured test candidate's onboarding state
    so the full flow can be demonstrated from the beginning.
    Requires TEST_RESET_SECRET in Authorization header.
    Only operates on the candidate identified by TEST_CANDIDATE_EMAIL.
    """
    if _runtime_environment() in _PRODUCTION_ENVIRONMENTS:
        raise HTTPException(status_code=404, detail="Not found.")
    if not TEST_RESET_SECRET:
        raise HTTPException(status_code=503, detail="Test reset is not configured.")
    if not TEST_CANDIDATE_EMAIL:
        raise HTTPException(
            status_code=503, detail="TEST_CANDIDATE_EMAIL is not configured."
        )
    if not authorization or authorization != f"Bearer {TEST_RESET_SECRET}":
        raise HTTPException(status_code=401, detail="Unauthorized.")

    async with SessionLocal() as db:
        row = await db.execute(
            text("SELECT id FROM candidates WHERE email = :email LIMIT 1"),
            {"email": TEST_CANDIDATE_EMAIL},
        )
        result = row.fetchone()

    if not result:
        raise HTTPException(
            status_code=404,
            detail=f"Test candidate '{TEST_CANDIDATE_EMAIL}' not found. "
            "Complete at least one full onboarding first.",
        )

    cid = str(result[0])
    logger.info("[test-reset] Resetting test candidate %s", cid)

    async with SessionLocal() as db:
        # Delete in FK-safe order (children before parent references)

        await db.execute(
            text("DELETE FROM eve_outbound_events WHERE candidate_id = :cid"),
            {"cid": cid},
        )

        await db.execute(
            text("DELETE FROM recruiter_interest_requests WHERE candidate_id = :cid"),
            {"cid": cid},
        )

        await db.execute(
            text("DELETE FROM candidate_activity_feed WHERE candidate_id = :cid"),
            {"cid": cid},
        )
        logger.info("[test-reset] Deleted candidate notifications")

        await db.execute(
            text("DELETE FROM candidate_job_recommendations WHERE candidate_id = :cid"),
            {"cid": cid},
        )
        logger.info("[test-reset] Reset candidate job/application state")

        await db.execute(
            text("DELETE FROM candidate_voice_intakes WHERE candidate_id = :cid"),
            {"cid": cid},
        )
        await db.execute(
            text("DELETE FROM candidate_voice_sessions WHERE candidate_id = :cid"),
            {"cid": cid},
        )
        logger.info("[test-reset] Reset voice intake")

        # Collect cert file paths before deleting rows
        cert_rows = await db.execute(
            text(
                "SELECT file_path FROM candidate_certificates WHERE candidate_id = :cid"
            ),
            {"cid": cid},
        )
        cert_paths = [r[0] for r in cert_rows.fetchall()]
        await db.execute(
            text("DELETE FROM candidate_certificates WHERE candidate_id = :cid"),
            {"cid": cid},
        )
        for p in cert_paths:
            if p:
                try:
                    Path(p).unlink(missing_ok=True)
                except Exception as e:
                    logger.warning(
                        "[test-reset] Could not delete cert file %s: %s", p, e
                    )
        logger.info("[test-reset] Deleted certificates")

        # Collect resume file path before deleting row
        resume_row = await db.execute(
            text(
                "SELECT source_path FROM internal_candidate_resumes WHERE "
                "candidate_id = :cid LIMIT 1"
            ),
            {"cid": cid},
        )
        resume_result = resume_row.fetchone()
        await db.execute(
            text("DELETE FROM internal_candidate_resumes WHERE candidate_id = :cid"),
            {"cid": cid},
        )
        if resume_result and resume_result[0]:
            try:
                Path(resume_result[0]).unlink(missing_ok=True)
            except Exception as e:
                logger.warning(
                    "[test-reset] Could not delete resume file %s: %s",
                    resume_result[0],
                    e,
                )
        logger.info("[test-reset] Deleted resume")

        # Reset onboarding fields; preserve id + email so LinkedIn re-auth
        # still matches this row and routes to /onboarding as a new candidate.
        await db.execute(
            text("""
                UPDATE candidates SET
                    name               = NULL,
                    phone              = NULL,
                    current_company    = NULL,
                    "current_role"     = NULL,
                    experience_years   = NULL,
                    location           = NULL,
                    summary            = NULL,
                    skills             = NULL,
                    work_experience    = NULL,
                    education          = NULL,
                    raw_data           = NULL,
                    parsing_status     = NULL,
                    resume_text        = NULL,
                    parsed_resume_json = NULL,
                    parsed_resume_text = NULL,
                    stage              = NULL,
                    stage_updated_at   = NULL,
                    updated_by_source  = 'test_reset',
                    updated_at         = now()
                WHERE id = :cid
            """),
            {"cid": cid},
        )
        logger.info("[test-reset] Reset onboarding state")

        await db.commit()

    await profile_cache.invalidate(cid)
    logger.info("[test-reset] Reset complete for candidate %s", cid)
    return {
        "status": "reset",
        "candidate_id": cid,
        "message": "Test candidate reset successfully",
    }

def _configure_voice_dependencies() -> None:
    _voice_service.configure_dependencies(globals())


def _voice_compatibility_delegate(name: str):
    def delegate(*args, **kwargs):
        _configure_voice_dependencies()
        return _voice_service.VOICE_IMPLEMENTATIONS[name](*args, **kwargs)

    delegate.__name__ = name
    delegate.__doc__ = f"Compatibility delegate for app.voice.service.{name}."
    return delegate


for _voice_name in _voice_service.VOICE_IMPLEMENTATIONS:
    if _voice_name not in globals():
        globals()[_voice_name] = _voice_compatibility_delegate(_voice_name)

for _voice_export_name, _voice_export_value in vars(_voice_service).items():
    if _voice_export_name.startswith("_") or _voice_export_name.isupper():
        if _voice_export_name not in globals():
            globals()[_voice_export_name] = _voice_export_value

for _voice_export_name in (
    "VoiceNote",
    "VoiceCandidateIntakeRequest",
    "VoiceCandidateIntakeProgressRequest",
):
    globals()[_voice_export_name] = getattr(_voice_service, _voice_export_name)

_configure_voice_dependencies()
_configure_profile_workflow_dependencies(globals())
_normalize_projects = _profile_normalize_projects
_projects_explicitly_named_in_work_experience = (
    _profile_projects_explicitly_named_in_work_experience
)

configure_pdf_dependencies(
    parse_raw_data=_parse_raw_data,
    is_open_ended_experience_value=_is_open_ended_experience_value,
    sort_experience_for_display=_sort_experience_for_display,
    normalize_projects=_normalize_projects,
)
_configure_profile_workflow_dependencies(globals())


def _refresh_profile_workflow_dependencies() -> None:
    _configure_profile_workflow_dependencies(globals())


def _merge_resume_into_existing_profile(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_merge_resume_into_existing_profile(*args, **kwargs)


async def _upsert_candidate(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return await _profile_upsert_candidate(*args, **kwargs)


async def _apply_profile_updates(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return await _profile_apply_profile_updates(*args, **kwargs)


async def _apply_profile_updates_in_transaction(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return await _profile_apply_profile_updates_in_transaction(*args, **kwargs)


def _normalize_certifications(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_normalize_certifications(*args, **kwargs)


def _normalize_skills(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_normalize_skills(*args, **kwargs)


def _merge_skills(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_merge_skills(*args, **kwargs)


def _merge_work_experience(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_merge_work_experience(*args, **kwargs)


def _merge_projects(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_merge_projects(*args, **kwargs)


def _normalize_projects(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_normalize_projects(*args, **kwargs)


def _projects_explicitly_named_in_work_experience(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_projects_explicitly_named_in_work_experience(*args, **kwargs)


def _merge_education(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_merge_education(*args, **kwargs)


def _merge_voice_into_profile(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_merge_voice_into_profile(*args, **kwargs)


def _normalize_preferred_roles(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_normalize_preferred_roles(*args, **kwargs)


def _normalize_preference_list(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_normalize_preference_list(*args, **kwargs)


def _normalize_employment_types(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return _profile_normalize_employment_types(*args, **kwargs)


async def _upsert_candidate_preferences(*args, **kwargs):
    _refresh_profile_workflow_dependencies()
    return await _profile_upsert_candidate_preferences(*args, **kwargs)


def _resume_processing_dependencies(
    *, extract_resume_text: Any | None = None
) -> ResumeProcessingDependencies:
    return ResumeProcessingDependencies(
        session_local=SessionLocal,
        profile_cache=profile_cache,
        openai_client=openai_client,
        sarvam_model=SARVAM_MODEL,
        bad_request_error=BadRequestError,
        openai_rate_limit_error=OpenAIRateLimitError,
        all_keys_rate_limited_error=AllKeysRateLimitedError,
        sarvam_authentication_error=SarvamAuthenticationError,
        sarvam_error=SarvamError,
        sarvam_rate_limit_error=SarvamRateLimitError,
        sarvam_timeout_error=SarvamTimeoutError,
        sanitize_profile_mapping=_sanitize_profile_field_mapping,
        log_provider_exception=_log_sarvam_chat_exception,
        upsert_candidate=_upsert_candidate,
        trigger_matching=_trigger_matching,
        detect_employment_gap=_detect_employment_gap,
        parse_raw_data=_parse_raw_data,
        normalize_profile_key=_normalize_profile_key,
        extract_resume_text=extract_resume_text or _resume_extract_resume_text,
        get_candidate_row=_get_candidate_row,
        read_upload_limited=_read_upload_limited,
        max_resume_bytes=MAX_RESUME_BYTES,
        docs_dir=DOCS_DIR,
        verify_candidate_session=_verify_candidate_session_token,
        verify_google_registration=_verify_google_registration_token,
        authorize_candidate=_authorize_candidate,
        get_bearer_token=_get_bearer_token,
        issue_candidate_session_token=_issue_candidate_session_token,
        load_candidate_certificates=_load_candidate_certificates,
        normalize_for_frontend=_normalize_for_frontend,
        resolve_candidate_document_path=_resolve_candidate_document_path,
        seed_employment_gaps=_seed_employment_gaps_after_parse,
    )


def _configure_resume_route_dependencies() -> None:
    dependencies = _resume_processing_dependencies()
    configure_resume_route_dependencies(
        ResumeRouteDependencies(
            processing=dependencies,
            extract_resume_text=_resume_extract_resume_text,
            extract_pdf_text=_extract_pdf_text,
            parse_resume_with_llm=_parse_resume_with_llm,
            active_candidates=_active_resume_background_candidates,
        )
    )


def _extract_resume_text(file_bytes: bytes, extension: str) -> tuple[str, bool]:
    return _resume_extract_resume_text(
        file_bytes,
        extension,
        pdf_extractor=_extract_pdf_text,
        word_extractor=_extract_word_text,
    )


async def _parse_resume_with_llm(
    resume_text: str,
    *,
    candidate_id: str | None = None,
    endpoint: str = "/api/onboarding/parse-resume",
    request_id: str | None = None,
) -> dict:
    _configure_resume_route_dependencies()
    return await _resume_parse_with_llm(
        resume_text,
        dependencies=_resume_processing_dependencies(),
        candidate_id=candidate_id,
        endpoint=endpoint,
        request_id=request_id,
    )


async def _run_resume_parse_in_background(
    candidate_id: str, file_bytes: bytes, filename: str
) -> None:
    _configure_resume_route_dependencies()
    await _resume_run_resume_parse_in_background(
        candidate_id,
        file_bytes,
        filename,
        dependencies=_resume_processing_dependencies(
            extract_resume_text=_extract_resume_text
        ),
        active_candidates=_active_resume_background_candidates,
        parse_resume=_parse_resume_with_llm,
    )


async def _seed_employment_gaps_after_parse(candidate_id: str, parsed: dict) -> None:
    await _resume_seed_employment_gaps_after_parse(
        candidate_id,
        parsed,
        dependencies=_resume_processing_dependencies(),
    )


async def parse_resume(*args, **kwargs):
    if "background_tasks" not in kwargs:
        kwargs["background_tasks"] = BackgroundTasks()
    _configure_resume_route_dependencies()
    return await _resume_parse_resume(*args, **kwargs)


async def retry_resume_processing(*args, **kwargs):
    _configure_resume_route_dependencies()
    return await _resume_retry_resume_processing(*args, **kwargs)


async def delete_resume(*args, **kwargs):
    _configure_resume_route_dependencies()
    return await _resume_delete_resume(*args, **kwargs)


async def verify_resume_identity(*args, **kwargs):
    _configure_resume_route_dependencies()
    return await _resume_verify_resume_identity(*args, **kwargs)


async def replace_resume(*args, **kwargs):
    _configure_resume_route_dependencies()
    return await _resume_replace_resume(*args, **kwargs)


def _configure_chat_dependencies() -> None:
    _chat_service.configure_dependencies(globals())


def _chat_compatibility_delegate(name: str):
    def delegate(*args, **kwargs):
        _configure_chat_dependencies()
        return _chat_service.CHAT_IMPLEMENTATIONS[name](*args, **kwargs)

    delegate.__name__ = name
    delegate.__doc__ = f"Compatibility delegate for app.chat.service.{name}."
    return delegate


for _chat_name in _chat_service.CHAT_IMPLEMENTATIONS:
    if _chat_name not in globals():
        globals()[_chat_name] = _chat_compatibility_delegate(_chat_name)

for _chat_export_name, _chat_export_value in vars(_chat_service).items():
    if (
        (_chat_export_name.startswith("_") or _chat_export_name.isupper())
        and not callable(_chat_export_value)
    ):
        if _chat_export_name not in globals():
            globals()[_chat_export_name] = _chat_export_value

for _chat_export_name in (
    "ChatMessageIn",
    "ChatRequest",
    "ChatResponse",
    "EveChatDecision",
):
    globals()[_chat_export_name] = getattr(_chat_service, _chat_export_name)

_configure_chat_dependencies()
_configure_voice_dependencies()
_configure_resume_route_dependencies()
_configure_storage_route_dependencies()
configure_profile_route_dependencies(_profile_route_dependencies())
api_router.include_router(resume_router)
api_router.include_router(chat_router)
api_router.include_router(voice_router)
app.include_router(storage_router)
app.include_router(profile_router)
app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "X-Total-Matching-Jobs"],
)

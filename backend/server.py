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
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from app.documents.docx_editor import UnsupportedDocxEdit, apply_changes as apply_docx_changes
from app.documents.job_resume_pdf import render_job_resume_pdf
from app.resume_fix.chat_service import (
    revert_changes_from_resume as revert_resume_fix_changes,
)
from app.resume_fix.chat_service import (
    apply_changes_to_resume as apply_resume_fix_changes,
)
from app.documents.pdf_editor import PdfEditError, apply_continuation_page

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

import profile_cache
from app.config import DATABASE_URL, ROOT_DIR
from app.db.infrastructure import SessionLocal, engine
from app.job_ingestion.lifecycle import candidate_visible_where
from app.lifecycle import middleware as _lifecycle_middleware
from app.lifecycle import runtime as _lifecycle_runtime
from app.lifecycle.schema import ensure_schema as _lifecycle_ensure_schema
from app.providers.registry import SARVAM_MODEL, openai_client
from app.auth import service as _auth_service
from app.auth import router as _auth_router_module
from app.auth.router import (
    configure_dependencies as configure_auth_route_dependencies,
    router as auth_router,
)
from app.recruiter.router import router as recruiter_router
from app.auth.service import CandidateAuthPayload
from app.billing import service as _billing_service
from app.billing import service as _billing_service
from app.billing.router import (
    CouponApplyRequest,
    RazorpayVerificationRequest,
    configure_dependencies as configure_billing_route_dependencies,
    router as billing_router,
)
from app.jobs import service as _jobs_service
from app.jobs.recruiter_interest import (
    RecruiterInterestDependencies,
    RecruiterInterestIn,
    configure_dependencies as configure_recruiter_interest_dependencies,
    internal_recruiter_interest as _jobs_internal_recruiter_interest,
)
from app.jobs import router as _jobs_router_module
from app.jobs.router import (
    configure_dependencies as configure_jobs_route_dependencies,
    router as jobs_router,
)
from app.workers import retry as _retry_worker_module
from app.notifications import service as _notifications_service
from app.notifications.router import (
    configure_dependencies as configure_notifications_route_dependencies,
    router as notifications_router,
)
from app.outbound_events import service as _outbound_events_service
from app.outbound_events.router import (
    configure_dependencies as configure_outbound_events_route_dependencies,
    router as outbound_events_router,
)

for _billing_export_name, _billing_export_value in vars(_billing_service).items():
    if _billing_export_name.isupper() and _billing_export_name not in globals():
        globals()[_billing_export_name] = _billing_export_value

# Early compatibility exports are required before FastAPI application setup.
_PRODUCTION_ENVIRONMENTS = _auth_service._PRODUCTION_ENVIRONMENTS
_DEVELOPMENT_ENVIRONMENTS = _auth_service._DEVELOPMENT_ENVIRONMENTS
for _auth_bootstrap_name, _auth_bootstrap_value in vars(_auth_service).items():
    if _auth_bootstrap_name.isupper() and _auth_bootstrap_name not in globals():
        globals()[_auth_bootstrap_name] = _auth_bootstrap_value


def _sync_auth_configuration() -> None:
    for _auth_name in vars(_auth_service):
        if _auth_name.isupper() and _auth_name in globals():
            setattr(_auth_service, _auth_name, globals()[_auth_name])


def _auth_early_delegate(name: str):
    def delegate(*args, **kwargs):
        _sync_auth_configuration()
        if "_configure_auth_dependencies" in globals():
            _configure_auth_dependencies()
        return getattr(_auth_service, name)(*args, **kwargs)

    delegate.__name__ = name
    delegate._auth_compatibility_default = True
    return delegate


for _auth_early_name in (
    "_runtime_environment",
    "_local_dev_auth_emails",
    "_validated_candidate_session_secret",
    "_issue_candidate_session_token",
    "_issue_google_registration_token",
    "_verify_google_registration_token",
    "_create_google_identity_or_resolve_winner",
    "_verify_candidate_session_token",
    "_authenticated_candidate_id",
    "_get_bearer_token",
    "_authorize_candidate",
    "_verify_document_view_session",
):
    globals()[_auth_early_name] = _auth_early_delegate(_auth_early_name)
from app.chat import service as _chat_service
from app.chat.service import ChatDependencies
from app.chat.router import router as chat_router
from app.voice import service as _voice_service
from app.voice.service import (
    VoiceDependencies,
    build_career_gap_vapi_vars as _voice_build_career_gap_vapi_vars,
)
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
    delete_certificate as _storage_delete_certificate,
    get_candidate_documents as _storage_get_candidate_documents,
    replace_certificate as _storage_replace_certificate,
    router as storage_router,
    upload_certificate as _storage_upload_certificate,
    upload_profile_photo as _storage_upload_profile_photo,
    view_certificate as _storage_view_certificate,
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
    candidate_photo_url as _profile_candidate_photo_url,
    detect_employment_gap as _profile_detect_employment_gap,
    employment_gap_answered as _profile_employment_gap_answered,
    _describe_experience_item as _profile_describe_experience_item,
    _employment_gap_key as _profile_employment_gap_key,
    parse_raw_data as _profile_parse_raw_data,
    _is_open_ended_experience_value as _profile_is_open_ended_experience_value,
    _normalize_experience_text as _profile_normalize_experience_text,
    is_actual_location as _profile_is_actual_location,
    _parse_experience_date as _profile_parse_experience_date,
    _sort_experience_for_display as _profile_sort_experience_for_display,
    _truncate_date_to_month as _profile_truncate_date_to_month,
    normalize_for_frontend as _profile_normalize_for_frontend,
)
from app.profile.strength import (
    apply_profile_strength_test_override as _profile_apply_profile_strength_test_override,
    build_profile_strength_source as _profile_build_profile_strength_source,
    calculate_profile_strength as _profile_calculate_profile_strength,
    effective_profile_strength_percent as _profile_effective_profile_strength_percent,
    has_photo as _profile_has_photo,
    has_preferences as _profile_has_preferences,
    has_projects as _profile_has_projects,
    has_target_role as _profile_has_target_role,
    has_work_experience as _profile_has_work_experience,
    is_fresher_profile as _profile_is_fresher_profile,
    profile_strength_weights as _profile_strength_weights_impl,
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
# Resume replacements processed at the same time (each holds a slot while
# it reads and parses); others wait in line for one. Uploads during
# onboarding run in the background and never take a slot.
RESUME_PROCESSING_CONCURRENCY = max(
    1, int(os.environ.get("RESUME_PROCESSING_CONCURRENCY", "6"))
)
RESUME_PROCESSING_TIMEOUT_SECONDS = 180
_PRODUCTION_ENVIRONMENTS = {"production", "prod"}
_DEVELOPMENT_ENVIRONMENTS = {"development", "dev", "local"}
SUPPORT_EMAIL_TO = "info@pontis.one"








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
            verify_document_view_session=_verify_document_view_session,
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










# ---------- Pydantic models ----------










# ---------- Helpers ----------


_normalize_experience_text = _profile_normalize_experience_text
_is_open_ended_experience_value = _profile_is_open_ended_experience_value
_parse_experience_date = _profile_parse_experience_date
_sort_experience_for_display = _profile_sort_experience_for_display
_truncate_date_to_month = _profile_truncate_date_to_month


_employment_gap_key = _profile_employment_gap_key
_describe_experience_item = _profile_describe_experience_item
_detect_employment_gap = _profile_detect_employment_gap
_employment_gap_answered = _profile_employment_gap_answered




def _build_career_gap_vapi_vars(profile: dict) -> dict:
    return _voice_build_career_gap_vapi_vars(profile)


def _normalize_for_frontend(c: dict) -> dict:
    return _profile_normalize_for_frontend(c, _profile_projection_dependencies())


def _profile_projection_dependencies() -> ProfileProjectionDependencies:
    from profile_strength_service import calculate_profile_strength_v2

    return ProfileProjectionDependencies(
        sort_experience=_profile_sort_experience_for_display,
        truncate_date_to_month=_profile_truncate_date_to_month,
        is_open_ended_experience_value=_profile_is_open_ended_experience_value,
        normalize_experience_text=_profile_normalize_experience_text,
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
        is_actual_location=_profile_is_actual_location,
    )


async def _get_candidate_profile_payload(candidate_id: str) -> dict:
    payload = await _profile_get_candidate_profile_payload(
        candidate_id, _profile_persistence_dependencies()
    )
    try:
        from app.profile.intelligence import build_candidate_intelligence

        candidate = await _get_candidate_row(candidate_id)
        intelligence_preferences = payload.get("_prefs_row") or {
            field: payload.get(field)
            for field in (
                "preferred_roles", "preferred_locations", "preferred_industries",
                "employment_types", "remote_preference", "willing_to_relocate",
                "expected_salary", "notice_period",
            )
        }
        payload["candidate_intelligence"] = build_candidate_intelligence(
            {**payload, "raw_data": candidate.get("raw_data")},
            intelligence_preferences,
            await _load_intake_ledger(candidate_id),
        ).model_dump(mode="json")
    except Exception as exc:
        logger.warning("[profile-intelligence] build failed for candidate=%s: %s", candidate_id, exc)
        payload["candidate_intelligence"] = None
    return payload


async def _enrich_profile_payload(candidate_id: str, payload: dict, candidate: dict) -> None:
    """Add prompt-first Eve state and overlay manual edits not yet written."""
    from app.profile.eve_runner import apply_pending_edits

    from app.profile.command_service import apply_overrides_to_payload

    payload["eve_ai"] = await _build_eve_ai_payload(candidate_id, payload, candidate)
    apply_pending_edits(payload, payload["eve_ai"].get("pending_edits") or [])
    # Explicit chat edits are enforced on every read, whatever any store says.
    apply_overrides_to_payload(payload, candidate)


async def _build_eve_ai_payload(candidate_id: str, payload: dict, candidate: dict) -> dict:
    """Expose prompt-first run status, the soft jobs gate and Vapi context."""
    from app.profile import eve_context, eve_runner

    from app.jobs.unlock import JOBS_UNLOCK_PERCENT, candidate_unlocked, remember_unlock

    detail = payload.get("profile_strength_detail") or {}
    percent = payload.get("profile_strength_percent") or 0
    unlocked = candidate_unlocked(candidate)
    if not unlocked and percent >= JOBS_UNLOCK_PERCENT:
        # New jobs stays open from now on, even if the score falls later.
        await remember_unlock(SessionLocal, candidate_id)
        unlocked = True
    roles_open = bool(detail["roles_open"]) if "roles_open" in detail else percent >= 90
    result: dict = {
        "status": {"requested_seq": 0, "completed_seq": 0, "failed_seq": 0, "status": "idle"},
        "roles_open": roles_open or unlocked,
        "visible_to_adam": bool(detail.get("visible_to_adam")),
        "resume_text": "",
        "resume_notes": "",
        "already_covered": "",
        "pending_edits": [],
    }
    try:
        state = await eve_runner.get_state(candidate_id)
        result["status"] = {
            key: state.get(key) for key in ("requested_seq", "completed_seq", "failed_seq", "status")
        }
        result["pending_edits"] = state.get("pending_edits") or []
    except Exception as exc:
        logger.warning("[eve-ai] state read failed for candidate=%s: %s", candidate_id, type(exc).__name__)
    try:
        raw = _parse_raw_data(candidate.get("raw_data"))
        eve_state = raw.get("eve_ai") if isinstance(raw.get("eve_ai"), dict) else {}
        writer = raw.get("profile_writer") if isinstance(raw.get("profile_writer"), dict) else None
        result["resume_text"] = eve_context.resume_text(candidate)
        result["resume_notes"] = str(eve_state.get("resume_notes") or "")
        preferences = candidate.get("_prefs_row") or {
            "preferred_roles": payload.get("preferred_roles"),
            "preferred_locations": payload.get("preferred_locations"),
            "remote_preference": payload.get("remote_preference"),
            "expected_salary": (
                payload.get("salary_expectation")
                if isinstance(payload.get("salary_expectation"), str)
                else None
            ),
            "notice_period": payload.get("notice_period"),
            "willing_to_relocate": payload.get("willing_to_relocate"),
        }
        result["already_covered"] = eve_context.build_already_known(
            writer, eve_state.get("analyst"), preferences
        )
    except Exception as exc:
        logger.warning("[eve-ai] context build failed for candidate=%s: %s", candidate_id, type(exc).__name__)
    return result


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
        enrich_payload_callback=_enrich_profile_payload,
    )


def _profile_update_dependencies() -> ProfileUpdateDependencies:
    return ProfileUpdateDependencies(
        persistence=_profile_persistence_dependencies(),
        increment_matching_profile_revision=_increment_matching_profile_revision,
        profile_update_transaction=_profile_update_transaction,
        trigger_matching=_trigger_matching,
        get_profile_payload=_get_candidate_profile_payload,
        request_profile_ai=_request_manual_edit_profile_ai,
    )


async def _request_manual_edit_profile_ai(candidate_id: str, **kwargs) -> int:
    from app.profile import eve_runner

    return await eve_runner.request_profile_ai(candidate_id, **kwargs)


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


_parse_raw_data = _profile_parse_raw_data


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
    return _profile_candidate_photo_url(
        candidate,
        raw_data,
        resolve_photo_path=_resolve_candidate_photo_path,
        build_photo_url=_photo_view_url,
    )


def _restore_candidate_photo(candidate_id: str, raw_data: dict) -> Path | None:
    return restore_candidate_photo(DOCS_DIR, candidate_id, raw_data)


_build_profile_strength_source = _profile_build_profile_strength_source


_apply_profile_strength_test_override = _profile_apply_profile_strength_test_override


async def _effective_profile_strength_percent(
    candidate_id: str, candidate: dict
) -> int:
    return await _profile_effective_profile_strength_percent(
        candidate_id, candidate, _profile_strength_dependencies()
    )


_has_work_experience = _profile_has_work_experience


def _has_photo(profile: dict, raw_data: dict) -> bool:
    return _profile_has_photo(profile, raw_data, _candidate_photo_url)


def _has_target_role(profile: dict, raw_data: dict) -> bool:
    return _profile_has_target_role(profile, raw_data)


def _has_projects(profile: dict, raw_data: dict) -> bool:
    return _profile_has_projects(profile, raw_data)


def _has_preferences(profile: dict, raw_data: dict) -> bool:
    return _profile_has_preferences(profile, raw_data)


_is_fresher_profile = _profile_is_fresher_profile


def _profile_strength_weights(profile: dict, raw_data: dict) -> dict[str, int]:
    return _profile_strength_weights_impl(profile, raw_data)


def _calculate_profile_strength(
    profile: dict, raw_data: dict | None = None, prefs_row: dict | None = None
) -> tuple[int, str]:
    return _profile_calculate_profile_strength(profile, raw_data, prefs_row)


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
# Education/certifications are useful enrichment, but are not required for a
# candidate to finish the intake.  Keep this explicit so an LLM cannot turn an
# optional omission into a completion blocker.
VOICE_INTAKE_OPTIONAL_TOPICS = frozenset({"education_certifications"})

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
        # Vapi's end-of-call report labels speakers "AI"/"User" (and
        # sometimes "Bot"/"Customer"); the browser uses "Assistant"/"Candidate".
        if role in {"assistant", "eve", "ai", "bot", "agent"}:
            notes.append({"role": "assistant", "text": text, "final": True})
        elif role in {"candidate", "user", "customer", "caller"}:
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
    '"narrative_facts": [{"category": "career_motivation", "value": "...", '
    '"evidence": "exact candidate wording", "confidence": 0.95}],'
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
    try:
        from app.profile.intelligence import build_unified_candidate_memory

        unified_memory = build_unified_candidate_memory(
            candidate_profile,
            candidate_profile.get("_prefs_row"),
            completed_turns,
        )
    except Exception:
        unified_memory = {
            "candidate_intelligence": {},
            "narrative_facts": [],
            "conversation_memory": {},
            "recent_turns": [],
        }
    candidate_intelligence = unified_memory["candidate_intelligence"]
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
        "narrative_facts": unified_memory["narrative_facts"][-20:],
        "conversation_memory": unified_memory["conversation_memory"],
        "recent_durable_context": unified_memory["recent_turns"],
        "candidate_intelligence": candidate_intelligence,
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
            # Do not erase structured missing-topic evidence merely because
            # the model also emitted its completed flag.  The deterministic
            # completion gate below owns this decision.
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
        and not (llm_analysis and llm_analysis.get("completed"))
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
        if _clean_str(gap.get("answer")):
            gap["status"] = "explained"

    def _answer_after_gap_question(question_text: str) -> str:
        question_key = _normalize_profile_key(question_text)
        for index, note in enumerate(normalized_incoming_notes):
            if _normalize_profile_key(note.get("text")) != question_key:
                continue
            if note.get("role") != "assistant":
                continue
            # A candidate answer belongs only to this assistant turn.  Once
            # the assistant asks another question, the segment is closed;
            # continuing to scan would attach a later unrelated answer (and
            # is especially unsafe with cumulative/repeated transcripts).
            for follower in normalized_incoming_notes[index + 1 :]:
                if follower.get("role") == "assistant":
                    break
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
            existing_gap["status"] = "explained"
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

    unresolved_missing_topics = {
        _normalize_profile_key(topic)
        for topic in (missing_topics or [])
        if _normalize_profile_key(topic)
        not in VOICE_INTAKE_OPTIONAL_TOPICS
        and _normalize_profile_key(topic) != "employment_gap"
    }
    unresolved_gaps = any(
        not _clean_str(gap.get("answer"))
        or str(gap.get("status") or "").lower() != "explained"
        for gap in employment_gaps
        if isinstance(gap, dict)
    )
    has_answered_turn = any(
        _clean_str(turn.get("question")) and _clean_str(turn.get("answer"))
        for turn in completed_turns
        if isinstance(turn, dict)
    )
    if unresolved_missing_topics and not pending_question and not current_question and not next_question:
        topic_aliases = {
            "skills_technologies": "skills",
            "education_certifications": "education",
            "responsibilities_projects": "projects",
            "availability_location": "location",
        }
        for topic in missing_topics or []:
            question = _INTAKE_TOPIC_QUESTIONS.get(topic_aliases.get(topic, topic))
            if question:
                current_question = question
                break
    # Completion is a backend invariant, not an LLM courtesy flag.  Evaluate
    # it after gap normalization so an answered gap cannot remain unresolved
    # merely because it was present in the persisted resume.
    completion_valid = (
        bool(is_completed)
        and has_answered_turn
        and not unresolved_gaps
        and not unresolved_missing_topics
        and not pending_question
        and not current_question
        and not next_question
    )
    if not completion_valid:
        is_completed = False
    status = "completed" if completion_valid else "in_progress"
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
    "name": "name",
    "location": "location",
    "bio": "bio",
    "headline": "current_role",
    "current_role": "current_role",
    "current_company": "current_company",
    "experience_years": "experience_years",
    "skills": "skills",
    "preferred_roles": "preferred_roles",
    "preferred_locations": "preferred_locations",
    "preferred_industries": "preferred_industries",
    "employment_types": "employment_types",
    "remote_preference": "remote_preference",
    "notice_period": "notice_period",
    "availability": "notice_period",
    "expected_salary": "expected_salary",
    "willing_to_relocate": "willing_to_relocate",
    "open_to_opportunities": "open_to_opportunities",
    "additional_information": "bio",
    "education": "education",
    "certifications": "certifications",
    "projects": "projects",
}


def _stable_intake_topic(question: str) -> str:
    q = _clean_str(question).lower()
    rules = (
        (
            "notice_period",
            ("notice period", "available to start", "when can you start", "availability"),
        ),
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
            r"\b(?:yes|yeah|yep|sure|absolutely|of course|i am|open to|ready|willing|flexible)\b.*\b(?:relocat|move)\b",
            value,
            re.I,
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


async def _record_intake_question_state(
    candidate_id: str,
    topic_id: str,
    question_text: str,
    channel: str = "chat",
    status: str = "ASKED",
    session_id: str | None = None,
) -> None:
    """Record a presented shared question without implying an answer."""
    await _upsert_intake_ledger(
        candidate_id,
        topic_id,
        channel,
        question_text=question_text,
        status=status,
        source_event_id=(f"{channel}:{session_id}:{topic_id}" if session_id else None),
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
            raw.get("current_location"),
            parsed_resume.get("location"),
            parsed_resume.get("current_location"),
        ),
        "bio": first_value(
            candidate.get("summary"),
            candidate.get("bio"),
            raw.get("bio"),
            parsed_resume.get("summary"),
            parsed_resume.get("bio"),
            parsed_resume.get("professional_summary"),
            raw.get("professional_summary"),
        ),
        "current_role": first_value(
            candidate.get("current_role"),
            candidate.get("headline"),
            raw.get("current_role"),
            raw.get("job_title"),
            parsed_resume.get("current_role"),
            parsed_resume.get("headline"),
            parsed_resume.get("job_title"),
        ),
        "experience_years": first_value(
            candidate.get("experience_years"),
            candidate.get("total_experience_years"),
            parsed_resume.get("experience_years"),
            parsed_resume.get("total_experience_years"),
            raw.get("experience_years"),
            raw.get("total_experience_years"),
            raw.get("voice_experience_years"),
        ),
        "skills": first_value(
            candidate.get("skills"), raw.get("skills"), parsed_resume.get("skills")
        ),
        "work_experience": first_value(
            candidate.get("work_experience"),
            raw.get("work_experience"),
            raw.get("experience"),
            parsed_resume.get("work_experience"),
            parsed_resume.get("experience"),
        ),
        "preferred_roles": preferences.get("preferred_roles")
        or raw.get("preferred_roles")
        or raw.get("target_roles")
        or parsed_resume.get("preferred_roles")
        or parsed_resume.get("target_roles"),
        "preferred_locations": preferences.get("preferred_locations")
        or raw.get("preferred_locations")
        or raw.get("location_preferences")
        or parsed_resume.get("preferred_locations")
        or parsed_resume.get("location_preferences"),
        "remote_preference": preferences.get("remote_preference")
        or raw.get("remote_preference")
        or raw.get("work_mode_preference")
        or raw.get("work_type_preference")
        or parsed_resume.get("remote_preference")
        or parsed_resume.get("work_mode_preference"),
        "preferred_industries": preferences.get("preferred_industries")
        or raw.get("preferred_industries")
        or raw.get("target_industries"),
        "employment_types": preferences.get("employment_types")
        or raw.get("employment_types")
        or raw.get("employment_type")
        or parsed_resume.get("employment_types")
        or parsed_resume.get("employment_type"),
        "willing_to_relocate": preferences.get("willing_to_relocate")
        if preferences.get("willing_to_relocate") is not None
        else first_value(
            raw.get("willing_to_relocate"),
            raw.get("open_to_relocate"),
            parsed_resume.get("willing_to_relocate"),
        ),
        "open_to_opportunities": preferences.get("open_to_opportunities")
        if preferences.get("open_to_opportunities") is not None
        else first_value(
            raw.get("open_to_opportunities"),
            parsed_resume.get("open_to_opportunities"),
        ),
        "notice_period": preferences.get("notice_period")
        or raw.get("notice_period")
        or raw.get("availability")
        or parsed_resume.get("notice_period")
        or parsed_resume.get("availability"),
        "expected_salary": preferences.get("expected_salary")
        or raw.get("expected_salary")
        or raw.get("salary_expectation")
        or parsed_resume.get("expected_salary")
        or parsed_resume.get("salary_expectation"),
        "education": first_value(
            candidate.get("education"),
            raw.get("education"),
            parsed_resume.get("education"),
        ),
        "certifications": first_value(
            raw.get("certifications"),
            candidate.get("candidate_certificates"),
            candidate.get("certifications"),
            raw.get("certificates"),
            parsed_resume.get("certifications"),
        ),
        "projects": first_value(
            raw.get("projects"),
            raw.get("project_history"),
            parsed_resume.get("projects"),
        ),
    }

    # Narrative facts are durable candidate answers, even when they have not
    # yet been rewritten into a structured profile field by the AI writer.
    # Treat an active fact as evidence for the corresponding intake topic so
    # the planner cannot ask the same question during the writer's async run.
    active_narrative_categories = {
        str(item.get("category") or "").casefold()
        for item in raw.get("narrative_facts") or []
        if isinstance(item, dict)
        and item.get("verification_status") != "superseded"
        and str(item.get("value") or "").strip()
    }
    narrative_topic_categories = {
        "work_experience": {"professional_experience", "achievement", "impact"},
        "skills": {"skills", "technical_skills", "professional_experience"},
        "projects": {"projects", "achievement", "impact"},
        "bio": {"career_motivation", "professional_background", "summary"},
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
        if status in {"ANSWERED", "SKIPPED", "INVALIDATED"}:
            continue
        if (
            saved not in (None, "", [])
            or status == "ANSWERED"
            or topic in evidence_topics
            or active_narrative_categories.intersection(
                narrative_topic_categories.get(topic, set())
            )
        ):
            continue
        question = _INTAKE_TOPIC_QUESTIONS.get(topic)
        if not question:
            continue
        questions.append(
            {
                "topic_id": topic,
                "question_id": ledger_item.get("question_id") or f"{topic}:canonical",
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


async def _trigger_matching(
    candidate_id: str,
    chat_session_id: str | None = None,
    chat_request_id: str | None = None,
    chat_owner_token: str | None = None,
    exclude_job_ids: Any = None,
) -> Any:
    """Fire-and-forget: refresh semantic job matches for a candidate.

    ``exclude_job_ids`` leaves out matches the candidate has already seen
    (Eve's "show me better jobs").
    """
    try:
        from candidate_job_matching_service import refresh_candidate_job_matches
        from candidate_job_matching_service import MatchingRefreshResult

        candidate = await _get_candidate_row(candidate_id)
        if candidate is None:
            result = MatchingRefreshResult(
                "candidate_missing",
                candidate_id,
                failure_stage="candidate_lookup",
                retryable=False,
            )
            logger.warning("[matching] candidate=%s is missing; refresh will not retry", candidate_id)
            return result
        parsing_status = str(candidate.get("parsing_status") or "").lower()
        if parsing_status != "completed":
            logger.info(
                "[matching] skipped candidate=%s resume_parsing_status=%s",
                candidate_id,
                parsing_status,
            )
            return MatchingRefreshResult(
                "profile_not_ready",
                candidate_id,
                snapshot_revision=int(candidate.get("matching_profile_revision") or 0),
                failure_stage="resume_parsing_not_completed",
                retryable=False,
            )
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
        if chat_session_id and chat_request_id and chat_owner_token:
            refreshed = await refresh_candidate_job_matches(
                candidate_id,
                candidate,
                SessionLocal,
                chat_request={
                    "session_id": chat_session_id,
                    "request_id": chat_request_id,
                    "owner_token": chat_owner_token,
                },
                **({"exclude_job_ids": exclude_job_ids} if exclude_job_ids else {}),
            )
        else:
            refreshed = await refresh_candidate_job_matches(
                candidate_id,
                candidate,
                SessionLocal,
                **({"exclude_job_ids": exclude_job_ids} if exclude_job_ids else {}),
            )
        if isinstance(refreshed, bool):
            refreshed = MatchingRefreshResult(
                "completed" if refreshed else "persistence_failed",
                candidate_id,
                failure_stage=None if refreshed else "legacy_boolean_failure",
                retryable=not refreshed,
            )
        logger.info(
            "[matching] refresh_result candidate=%s status=%s stage=%s "
            "revision=%s lease_generation=%s persisted=%s diagnostics=%s",
            candidate_id,
            refreshed.status,
            refreshed.failure_stage,
            refreshed.snapshot_revision,
            refreshed.lease_generation,
            refreshed.recommendations_persisted,
            refreshed.diagnostics,
        )
        if refreshed.status == "completed":
            if refreshed.snapshot_revision is None:
                logger.error(
                    "[matching] completed result missing verified snapshot revision for candidate=%s",
                    candidate_id,
                )
                await _schedule_recommendation_refresh_retry(
                    candidate_id,
                    int(candidate.get("matching_profile_revision") or 0),
                    "missing_snapshot_revision",
                    immediate=False,
                )
                return MatchingRefreshResult(
                    "persistence_failed",
                    candidate_id,
                    failure_stage="missing_snapshot_revision",
                    retryable=True,
                )
            # Direct triggers persist recommendations, but do not own retry
            # rows. The retry worker completes only its claimed row.
        elif refreshed.status == "lease_contention":
            return refreshed
        elif refreshed.status == "completed_empty":
            return refreshed
        elif not refreshed.retryable:
            logger.warning(
                "[matching] terminal refresh outcome candidate=%s status=%s stage=%s",
                candidate_id,
                refreshed.status,
                refreshed.failure_stage,
            )
        else:
            await _schedule_recommendation_refresh_retry(
                candidate_id,
                int(candidate.get("matching_profile_revision") or 0),
                refreshed.status,
                immediate=False,
            )
        return refreshed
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
        from candidate_job_matching_service import MatchingRefreshResult

        return MatchingRefreshResult(
            "retrieval_failed", candidate_id,
            failure_stage=type(e).__name__, retryable=True,
            diagnostics={"exception_type": type(e).__name__},
        )


def _voice_intake_completed_for_matching(candidate: dict) -> bool:
    """Require usable persisted profile data, not completed workflow status."""
    from candidate_job_matching_service import candidate_ready_for_matching

    ready, reason = candidate_ready_for_matching(candidate)
    logger.info("[matching] API readiness=%s reason=%s", ready, reason)
    return ready


def _schedule_voice_intake_matching(
    candidate_id: str, status: str, completion_transition: bool = False
) -> None:
    """Schedule matching only for a real voice-intake completion transition."""
    if status != "completed" or not completion_transition:
        return

    async def _schedule_completion_matching() -> None:
        candidate = await _get_candidate_row(candidate_id)
        revision = int((candidate or {}).get("matching_profile_revision") or 0)
        # The durable retry row is the single execution hand-off.  Its
        # candidate_id uniqueness and row-level upsert locking make repeated
        # completion events idempotent and prevent a second direct refresh
        # from racing the retry worker.
        claimed = await _schedule_recommendation_refresh_retry(
            candidate_id,
            revision,
            "voice_intake_completed",
            immediate=True,
            claim_voice_completion=True,
        )
        if not claimed:
            logger.info(
                "[matching] completion already claimed candidate=%s revision=%s",
                candidate_id,
                revision,
            )

    asyncio.ensure_future(_schedule_completion_matching())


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




async def get_candidate_profile(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    return await _profile_get_candidate_profile_payload(
        candidate_id, _profile_persistence_dependencies()
    )

@api_router.get("/candidate/{candidate_id}/linkedin-apply-access")
async def get_linkedin_apply_access(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    candidate = await _get_candidate_row(candidate_id)
    raw = _parse_raw_data(candidate.get("raw_data"))
    context = raw.get("linkedin_apply_context")
    if not isinstance(context, dict) or context.get("source") != "linkedin":
        return {"authorized": False}
    job_id = str(context.get("job_id") or "")
    if not job_id:
        return {"authorized": False}
    expires_at = context.get("expires_at")
    if expires_at:
        try:
            if datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")) <= datetime.now(UTC):
                return {"authorized": False}
        except ValueError:
            return {"authorized": False}
    async with SessionLocal() as db:
        row = await db.execute(text(f"""
            SELECT id FROM job_descriptions
            WHERE id = CAST(:job_id AS uuid)
              AND {candidate_visible_where("jd")}
            LIMIT 1
        """), {"job_id": job_id})
        if not row.first():
            return {"authorized": False}
    return {"authorized": True, "job_id": job_id}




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
    # Building a PDF is CPU work; a worker thread keeps other users moving.
    content = await asyncio.to_thread(_build_candidate_profile_pdf, profile)
    return Response(
        content=content,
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


async def upload_certificate(
    candidate_id: str,
    file: UploadFile = File(...),  # noqa: B008
    authorization: str | None = Header(default=None),
):
    _configure_storage_route_dependencies()
    return await _storage_upload_certificate(candidate_id, file, authorization)


async def view_certificate(
    candidate_id: str,
    cert_id: str,
    download: bool = False,
    authorization: str | None = Header(default=None),
    candidate_token: str | None = Form(default=None),
):
    _configure_storage_route_dependencies()
    return await _storage_view_certificate(
        candidate_id, cert_id, download, authorization, candidate_token
    )


async def delete_certificate(
    candidate_id: str, cert_id: str, authorization: str | None = Header(default=None)
):
    _configure_storage_route_dependencies()
    return await _storage_delete_certificate(candidate_id, cert_id, authorization)


async def replace_certificate(
    candidate_id: str,
    cert_id: str,
    file: UploadFile = File(...),  # noqa: B008
    authorization: str | None = Header(default=None),
):
    _configure_storage_route_dependencies()
    return await _storage_replace_certificate(
        candidate_id, cert_id, file, authorization
    )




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
ALTER_VOICE_INTAKES_ADD_CALL_ID = """
ALTER TABLE candidate_voice_intakes ADD COLUMN IF NOT EXISTS vapi_call_id TEXT
"""
CREATE_VOICE_INTAKES_CALL_INDEX = """
CREATE INDEX IF NOT EXISTS idx_cvi_candidate_call
ON candidate_voice_intakes(candidate_id, vapi_call_id)
WHERE vapi_call_id IS NOT NULL
"""
ALTER_VAPI_EVENTS_ADD_RETRY = """
ALTER TABLE candidate_voice_provider_events
    ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS last_error TEXT,
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
"""
ALTER_CANDIDATES_ADD_RESUME_ERROR = """
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS last_error TEXT
"""
# Also in migrations/20261222_resume_parsing_started_at.sql; kept here so the
# resume upload works even when MIGRATIONS_ON_STARTUP is off.
ALTER_CANDIDATES_ADD_PARSING_STARTED_AT = """
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS parsing_started_at TIMESTAMPTZ
"""
CREATE_EVE_AI_STATE_TABLE = """
CREATE TABLE IF NOT EXISTS candidate_eve_ai_state (
    candidate_id UUID PRIMARY KEY REFERENCES candidates(id) ON DELETE CASCADE,
    requested_seq BIGINT NOT NULL DEFAULT 0,
    completed_seq BIGINT NOT NULL DEFAULT 0,
    failed_seq BIGINT NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'idle',
    last_source TEXT,
    last_error TEXT,
    writer_seen_candidate_messages INTEGER NOT NULL DEFAULT 0,
    pending_edits JSONB NOT NULL DEFAULT '[]'::jsonb,
    requested_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""
CREATE_EVE_AI_STATE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_ceas_pending
ON candidate_eve_ai_state(updated_at)
WHERE requested_seq > completed_seq
"""

ALTER_CANDIDATE_JOB_RECS_ADD_REASON = """
ALTER TABLE candidate_job_recommendations
ADD COLUMN IF NOT EXISTS hidden_reason TEXT
"""













CREATE_APPLICATION_RESUMES_TABLE = (
    "\nCREATE TABLE IF NOT EXISTS candidate_application_resumes (\n  "
    "  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),\n    candidate"
    "_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,"
    "\n    recommendation_id UUID NOT NULL REFERENCES candidate_job_"
    "recommendations(id) ON DELETE CASCADE,\n    job_id UUID REFEREN"
    "CES job_descriptions(id) ON DELETE SET NULL,\n    company_name "
    "TEXT NOT NULL,\n    company_identity TEXT NOT NULL,\n    file_name TEXT NOT NULL,\n    file_path TEXT"
    " NOT NULL,\n    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),\n"
    "    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),\n    UNIQUE "
    "(candidate_id, company_identity)\n)\n"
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
        await db.execute(text(ALTER_VOICE_INTAKES_ADD_CALL_ID))
        await db.execute(text(CREATE_VOICE_INTAKES_CALL_INDEX))
        await db.execute(text(ALTER_VAPI_EVENTS_ADD_RETRY))
        await db.execute(text(ALTER_CANDIDATES_ADD_RESUME_ERROR))
        await db.execute(text(ALTER_CANDIDATES_ADD_PARSING_STARTED_AT))
        await db.execute(text(CREATE_EVE_AI_STATE_TABLE))
        await db.execute(text(CREATE_EVE_AI_STATE_INDEX))
        await db.commit()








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




# ---------- Mutual Interest endpoints ----------






# ---------- Jobs endpoints ----------

# The daily allowance resets at midnight in the product timezone, not at the
# database server's midnight.





















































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
    # Persist the generated artifact through the same candidate-owned resume
    # store used by uploads and replacements. DOCX originals are edited from
    # the latest approved DOCX copy; PDFs retain the ReportLab fallback.
    original_mime = str(raw.get("original_resume_mime_type") or "").lower()
    document_changes = updates.get("document_changes")
    if document_changes is not None and not isinstance(document_changes, list):
        raise HTTPException(status_code=422, detail="document_changes must be a list.")
    document_changes = document_changes or []
    applied_ids = set(raw.get("applied_document_change_ids") or [])
    pending_changes = []
    seen_ids = set()
    for change in document_changes:
        if not isinstance(change, dict):
            raise HTTPException(status_code=422, detail="Each document change must be an object.")
        change_id = str(change.get("change_id") or "").strip()
        try:
            uuid.UUID(change_id)
        except (ValueError, AttributeError):
            raise HTTPException(status_code=422, detail="Each document change requires a valid change_id.") from None
        if change_id in seen_ids:
            continue
        seen_ids.add(change_id)
        if change_id not in applied_ids:
            pending_changes.append(change)
    original_key = raw.get("original_resume_storage_key")
    original_path = (
        _resolve_candidate_document_path(candidate_id, "resume", original_key)
        if original_key
        else None
    )
    latest_key = raw.get("edited_resume_storage_key")
    latest_path = (
        _resolve_candidate_document_path(candidate_id, "resume", latest_key)
        if latest_key
        else None
    )
    docx_source = latest_path if latest_path and latest_path.is_file() else original_path
    edited_document_path = None
    if original_mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        if not pending_changes:
            if latest_path and latest_path.is_file():
                updated_resume_path = latest_path
                stored_name = latest_path.name
                generated_artifact = latest_path
            else:
                raise HTTPException(status_code=422, detail="Approve at least one document change before saving a DOCX resume.")
        else:
            generated_artifact = None
        if not docx_source or not docx_source.is_file():
            raise HTTPException(status_code=404, detail="The original DOCX resume is unavailable.")
        if pending_changes:
            resume_dir = _candidate_storage_dir(candidate_id) / "resume"
            resume_dir.mkdir(parents=True, exist_ok=True)
            edited_name = f"edited_resume_v{int(raw.get('document_edit_version') or 0) + 1}.docx"
            edited_document_path = (resume_dir / edited_name).resolve()
            try:
                apply_docx_changes(docx_source, edited_document_path, pending_changes)
            except (UnsupportedDocxEdit, OSError) as exc:
                edited_document_path.unlink(missing_ok=True)
                raise HTTPException(status_code=422, detail=f"The DOCX resume could not be updated safely: {exc}") from exc
            raw["edited_resume_storage_key"] = edited_name
            raw["edited_resume_mime_type"] = original_mime
            raw["document_edit_version"] = int(raw.get("document_edit_version") or 0) + 1
            raw["edited_resume_fingerprint"] = hashlib.sha256(edited_document_path.read_bytes()).hexdigest()
            generated_artifact = edited_document_path
    else:
        pdf_source = latest_path if latest_path and latest_path.is_file() else original_path
        if pending_changes and pdf_source and pdf_source.is_file():
            resume_dir = _candidate_storage_dir(candidate_id) / "resume"
            resume_dir.mkdir(parents=True, exist_ok=True)
            edited_name = f"edited_resume_v{int(raw.get('document_edit_version') or 0) + 1}.pdf"
            edited_document_path = (resume_dir / edited_name).resolve()
            try:
                generated_artifact, new_ids = await asyncio.to_thread(
                    apply_continuation_page,
                    pdf_source,
                    edited_document_path,
                    pending_changes,
                    applied_ids=applied_ids,
                )
            except PdfEditError as exc:
                edited_document_path.unlink(missing_ok=True)
                raise HTTPException(status_code=422, detail=f"The PDF continuation could not be generated safely: {exc}") from exc
            raw["edited_resume_storage_key"] = edited_name
            raw["edited_resume_mime_type"] = "application/pdf"
            raw["document_edit_version"] = int(raw.get("document_edit_version") or 0) + 1
            raw["edited_resume_fingerprint"] = hashlib.sha256(generated_artifact.read_bytes()).hexdigest()
        elif not pending_changes and latest_path and latest_path.is_file():
            generated_artifact = latest_path
        else:
            pdf_profile = _resume_editor_pdf_profile(next_values, raw)
            pdf_bytes = await asyncio.to_thread(
                _build_candidate_profile_pdf, pdf_profile
            )
            generated_artifact = None
    if generated_artifact is None:
        resume_dir = _candidate_storage_dir(candidate_id) / "resume"
        resume_dir.mkdir(parents=True, exist_ok=True)
        stored_name = f"{uuid.uuid4()}.pdf"
        updated_resume_path = (resume_dir / stored_name).resolve()
        temporary_path = updated_resume_path.with_name(f".{stored_name}.{uuid.uuid4().hex}.tmp")
        try:
            temporary_path.write_bytes(pdf_bytes)
            os.replace(temporary_path, updated_resume_path)
        except Exception as exc:
            temporary_path.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail="Could not save the updated resume document.") from exc
    else:
        updated_resume_path = generated_artifact
        stored_name = updated_resume_path.name
    raw["updated_resume_file_path"] = str(updated_resume_path)
    raw["applied_document_change_ids"] = sorted(applied_ids | {change["change_id"] for change in pending_changes})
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
    source_filename = f"updated_resume_{uuid.uuid4().hex[:8]}.{updated_resume_path.suffix.lstrip('.') }"
    fingerprint = hashlib.sha256(updated_resume_path.read_bytes()).hexdigest()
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
                    # Keep the immutable upload metadata untouched. The
                    # generated PDF is tracked through raw_data and the
                    # application-resume artifact, not by replacing the
                    # original document record.
                    logger.info(
                        "[resume-editor] preserving original resume record for %s",
                        candidate_id,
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


_DOCX_MIME_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)


def _readable_pdf(path: Path | None) -> Path | None:
    """``path`` when it is an existing file that starts like a PDF."""
    if not path or not path.is_file():
        return None
    try:
        with path.open("rb") as handle:
            return path if handle.read(5) == b"%PDF-" else None
    except OSError:
        return None


async def _recommendation_original_resume(
    candidate_id: str, candidate: dict
) -> Path | None:
    """The uploaded resume Fix My Resume edits, found as the live view finds it.

    The stored original key, then the profile's resume path, then the latest
    internal resume record. Only PDF and DOCX files can be edited in place.
    """

    def usable(key: object) -> Path | None:
        path = (
            _resolve_candidate_document_path(candidate_id, "resume", key)
            if key
            else None
        )
        if path and path.is_file() and path.suffix.casefold() in {".pdf", ".docx"}:
            return path
        return None

    raw = _parse_raw_data(candidate.get("raw_data"))
    keys = (raw.get("original_resume_storage_key"), candidate.get("resume_file_path"))
    for key in keys:
        path = usable(key)
        if path:
            return path
    try:
        async with SessionLocal() as db:
            result = await db.execute(
                text("""
                    SELECT source_path FROM internal_candidate_resumes
                    WHERE candidate_id = :cid
                    ORDER BY created_at DESC
                    LIMIT 1
                """),
                {"cid": candidate_id},
            )
            row = result.mappings().first()
    except Exception:  # noqa: BLE001 - the lookup is a best-effort fallback
        logger.info(
            "original_resume_lookup_failed candidate=%s", candidate_id, exc_info=True
        )
        return None
    return usable(row.get("source_path")) if row else None


def _apply_docx_changes_that_fit(
    source: Path, destination: Path, changes: list[dict]
) -> list[str]:
    """Write every change that applies; return the ids of those that don't.

    As with a PDF, one change that cannot be placed is left out (and the
    candidate told) instead of failing the save, so it never blocks every
    later save and every retry.
    """
    try:
        apply_docx_changes(source, destination, changes)
        return []
    except UnsupportedDocxEdit:
        destination.unlink(missing_ok=True)
    accepted: list[dict] = []
    unplaced: list[str] = []
    for change in changes:
        try:
            apply_docx_changes(source, destination, [*accepted, change])
        except UnsupportedDocxEdit:
            unplaced.append(str(change.get("change_id")))
            continue
        accepted.append(change)
    if accepted:
        apply_docx_changes(source, destination, accepted)
    else:
        destination.write_bytes(source.read_bytes())
    return unplaced


async def _save_recommendation_resume_updates(
    candidate_id: str, recommendation_id: str, updates: dict
) -> dict:
    """Persist Fix My Resume edits without mutating the canonical candidate."""
    candidate = await _get_candidate_row(candidate_id)
    job = await _jobs_service._get_job_match_improvement_row(candidate_id, recommendation_id)
    if not isinstance(updates, dict):
        raise HTTPException(status_code=422, detail="No resume changes were provided.")
    # Continue from this recommendation's latest approved snapshot when one
    # exists. The canonical candidate profile and original upload are shared
    # sources and must not erase recommendation-scoped edits on later saves.
    scoped = await _jobs_service.get_recommendation_resume_state(candidate_id, recommendation_id)
    scoped_resume = _parse_raw_data(scoped.get("parsed_resume_json")) if scoped else None
    editable = scoped_resume if isinstance(scoped_resume, dict) else _resume_editor_payload(candidate)
    next_values = dict(editable)
    for key in (
        "name", "email", "phone", "location", "headline", "bio",
        "skills", "work_experience", "education", "certifications", "projects",
        "experience_years",
    ):
        if key in updates and updates[key] is not None:
            next_values[key] = updates[key]
    for key in ("skills", "work_experience", "education", "certifications", "projects"):
        if not isinstance(next_values.get(key), list):
            raise HTTPException(status_code=422, detail=f"{key} must be a list.")
    next_values["skills"] = _normalize_skills(next_values["skills"], certifications=next_values["certifications"])
    next_values["certifications"] = _normalize_certifications(next_values["certifications"])
    next_values["projects"] = _normalize_projects(next_values["projects"])
    try:
        next_values["experience_years"] = float(next_values["experience_years"]) if next_values["experience_years"] not in (None, "") else None
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="experience_years must be numeric.") from None

    async with SessionLocal() as db:
        result = await db.execute(
            text("""
                SELECT * FROM candidate_recommendation_resumes
                WHERE candidate_id = :cid AND recommendation_id = :rid
                FOR UPDATE
            """),
            {"cid": candidate_id, "rid": recommendation_id},
        )
        scoped = result.mappings().first()
    raw = _parse_raw_data(candidate.get("raw_data"))
    original_key = raw.get("original_resume_storage_key")
    original_path = await _recommendation_original_resume(candidate_id, candidate)
    scoped_root = (_candidate_storage_dir(candidate_id) / "recommendations" / recommendation_id / "resume").resolve()
    scoped_root.mkdir(parents=True, exist_ok=True)
    latest_key = scoped.get("edited_resume_storage_key") if scoped else None
    latest_path = (scoped_root / Path(latest_key).name).resolve() if latest_key else None
    if latest_path and not latest_path.is_file():
        latest_path = None
    # The file itself decides how it is edited, exactly as in the live view.
    original_mime = (
        _DOCX_MIME_TYPE
        if original_path and original_path.suffix.casefold() == ".docx"
        else "application/pdf"
    )
    changes = updates.get("document_changes") or []
    applied_ids = set(scoped.get("applied_document_change_ids") or []) if scoped else set()
    # Changes the candidate undid in the editor: taken out of the document and
    # out of the structured copy used for matching.
    removed: set[str] = set()
    for item in updates.get("removed_change_ids") or []:
        try:
            removed.add(str(uuid.UUID(str(item))))
        except (ValueError, AttributeError):
            raise HTTPException(
                status_code=422,
                detail="Removed change identifiers must be valid UUIDs.",
            ) from None
    pending = []
    for item in changes:
        if not isinstance(item, dict):
            raise HTTPException(status_code=422, detail="Each document change must be an object.")
        change_id = str(item.get("change_id") or "").strip()
        try:
            uuid.UUID(change_id)
        except (ValueError, AttributeError):
            raise HTTPException(status_code=422, detail="Each document change requires a valid change_id.") from None
        if item.get("requires_approval") is not True or not str(item.get("candidate_evidence") or "").strip():
            raise HTTPException(status_code=422, detail="Only approved, evidenced document changes can be saved.")
        if change_id not in applied_ids and change_id not in removed:
            pending.append({**item, "change_id": change_id})
    version = int(scoped.get("document_edit_version") or 0) if scoped else 0
    existing_parsed = _parse_raw_data(scoped.get("parsed_resume_json")) if scoped else {}
    existing_document_changes = existing_parsed.get("_applied_document_changes") if isinstance(existing_parsed, dict) else []
    if not isinstance(existing_document_changes, list):
        existing_document_changes = []
    undone = [
        item for item in existing_document_changes
        if isinstance(item, dict) and str(item.get("change_id")) in removed
    ]
    existing_document_changes = [
        item for item in existing_document_changes
        if isinstance(item, dict) and str(item.get("change_id")) not in removed
    ]
    if undone:
        next_values.update(revert_resume_fix_changes(next_values, undone))
    if pending:
        # The server is the one place an approved change is turned into the
        # structured copy used for matching, so the score always reflects
        # exactly what was written into the document.
        next_values.update(apply_resume_fix_changes(next_values, pending))
    if undone or pending:
        next_values["skills"] = _normalize_skills(
            next_values["skills"], certifications=next_values["certifications"]
        )
    # Left over from the retired "regenerate the whole PDF" mode.
    next_values.pop("_document_mode", None)
    unplaced_ids: list[str] = []
    edit_docx = original_mime == _DOCX_MIME_TYPE and original_path is not None
    latest_docx = (
        latest_path if latest_path and latest_path.suffix == ".docx" else None
    )
    if edit_docx and not pending and not undone:
        # Nothing new for the document (for example an unsaved change that
        # was undone): keep this job's current copy.
        destination = latest_docx
        if destination is None:
            destination = scoped_root / f"edited_resume_v{version + 1}.docx"
            destination.write_bytes(original_path.read_bytes())
        mime = original_mime
    elif edit_docx:
        # Undoing a change re-applies the remaining ones to the original.
        source = original_path if undone else (latest_docx or original_path)
        docx_changes = (
            [*existing_document_changes, *pending]
            if undone or not latest_docx
            else pending
        )
        destination = scoped_root / f"edited_resume_v{version + 1}.docx"
        try:
            if docx_changes:
                unplaced_ids = _apply_docx_changes_that_fit(
                    source, destination, docx_changes
                )
            else:
                destination.write_bytes(source.read_bytes())
        except OSError as exc:
            destination.unlink(missing_ok=True)
            raise HTTPException(status_code=422, detail=f"The DOCX resume could not be updated safely: {exc}") from exc
        mime = original_mime
    else:
        original_pdf = _readable_pdf(original_path)
        if original_pdf and (pending or undone or not latest_path):
            # The candidate's own PDF, edited in place: every approved change
            # for this job is rendered from the untouched upload, so edits
            # never stack on an already edited file. A change that cannot be
            # placed in its own section is left out; no section is ever added.
            destination = scoped_root / f"edited_resume_v{version + 1}.pdf"
            try:
                rendered = await asyncio.to_thread(
                    render_job_resume_pdf,
                    original_pdf,
                    destination,
                    [*existing_document_changes, *pending],
                )
            except (PdfEditError, OSError) as exc:
                destination.unlink(missing_ok=True)
                raise HTTPException(
                    status_code=422,
                    detail=f"The PDF resume could not be updated safely: {exc}",
                ) from exc
            unplaced_ids = rendered.unplaced_ids
        elif original_pdf and latest_path and latest_path.suffix == ".pdf":
            destination = latest_path
        else:
            # No uploaded file to edit: the candidate edits the text version,
            # so this job's resume is built from exactly that text (including
            # undone changes and edits typed in the editor).
            destination = scoped_root / f"edited_resume_v{version + 1}.pdf"
            destination.write_bytes(
                await asyncio.to_thread(
                    _build_candidate_profile_pdf,
                    _resume_editor_pdf_profile(next_values, raw),
                )
            )
        mime = "application/pdf"
    fingerprint = hashlib.sha256(destination.read_bytes()).hexdigest()
    parsed = {
        **next_values,
        "name": str(next_values.get("name") or "").strip(),
        "email": str(next_values.get("email") or "").strip(),
        "phone": str(next_values.get("phone") or "").strip(),
        "location": str(next_values.get("location") or "").strip(),
        "headline": str(next_values.get("headline") or "").strip(),
        "bio": str(next_values.get("bio") or "").strip(),
    }
    unplaced = set(unplaced_ids)
    if unplaced:
        # The document does not show these changes, so the copy used for
        # matching must not claim them either.
        dropped = [
            item for item in [*existing_document_changes, *pending]
            if str(item.get("change_id")) in unplaced
        ]
        parsed.update(revert_resume_fix_changes(parsed, dropped))
    parsed["_applied_document_changes"] = [
        item for item in [*existing_document_changes, *pending]
        if item.get("change_id") and str(item.get("change_id")) not in unplaced
    ]
    parsed.pop("_fallback_change_ids", None)
    existing_confirmation_state = scoped.get("confirmation_state") or {} if scoped else {}
    confirmation_state = {
        **(existing_confirmation_state if isinstance(existing_confirmation_state, dict) else {}),
        **(updates.get("confirmation_state") or {}),
        "rejected_change_ids": sorted(set(
            (existing_confirmation_state.get("rejected_change_ids", []) if isinstance(existing_confirmation_state, dict) else [])
            + (updates.get("rejected_change_ids") or [])
        )),
        # Changes the candidate undid stay closed: never offered again as an
        # open suggestion. (Unlike a rejection, Eve may suggest it anew.)
        "removed_change_ids": sorted(
            set(
                existing_confirmation_state.get("removed_change_ids", [])
                if isinstance(existing_confirmation_state, dict)
                else []
            )
            | removed
        ),
    }
    metadata = {
        "candidate_id": candidate_id,
        "recommendation_id": recommendation_id,
        "job_id": str(job.get("job_id") or job.get("id") or "") or None,
        "original_resume_storage_key": original_key,
        "original_resume_fingerprint": raw.get("original_resume_fingerprint"),
        "original_resume_mime_type": raw.get("original_resume_mime_type"),
        "edited_resume_storage_key": destination.name,
        "edited_resume_filename": destination.name,
        "edited_resume_mime_type": mime,
        "edited_resume_fingerprint": fingerprint,
        "document_edit_version": version + 1,
        "parsed_resume_json": json.dumps(parsed),
        "applied_document_change_ids": json.dumps(sorted(
            (applied_ids | {item["change_id"] for item in pending})
            - unplaced - removed
        )),
        "confirmation_state": json.dumps(confirmation_state),
    }
    async with SessionLocal() as db:
        await db.execute(text("""
            INSERT INTO candidate_recommendation_resumes
                (candidate_id, recommendation_id, job_id,
                 original_resume_storage_key, original_resume_fingerprint,
                 original_resume_mime_type, edited_resume_storage_key,
                 edited_resume_filename, edited_resume_mime_type,
                 edited_resume_fingerprint, document_edit_version,
                 parsed_resume_json, applied_document_change_ids,
                 confirmation_state)
            VALUES (:candidate_id, :recommendation_id, :job_id,
                    :original_resume_storage_key, :original_resume_fingerprint,
                    :original_resume_mime_type, :edited_resume_storage_key,
                    :edited_resume_filename, :edited_resume_mime_type,
                    :edited_resume_fingerprint, :document_edit_version,
                    CAST(:parsed_resume_json AS jsonb),
                    CAST(:applied_document_change_ids AS jsonb),
                    CAST(:confirmation_state AS jsonb))
            ON CONFLICT (candidate_id, recommendation_id) DO UPDATE SET
                job_id = EXCLUDED.job_id,
                edited_resume_storage_key = EXCLUDED.edited_resume_storage_key,
                edited_resume_filename = EXCLUDED.edited_resume_filename,
                edited_resume_mime_type = EXCLUDED.edited_resume_mime_type,
                edited_resume_fingerprint = EXCLUDED.edited_resume_fingerprint,
                document_edit_version = EXCLUDED.document_edit_version,
                parsed_resume_json = EXCLUDED.parsed_resume_json,
                applied_document_change_ids = EXCLUDED.applied_document_change_ids,
                confirmation_state = EXCLUDED.confirmation_state,
                updated_at = now()
        """), metadata)
        await db.commit()
    return {
        "updated": True,
        "matching_changed": False,
        "changed": list(updates.keys()),
        "artifact": metadata,
        "unplaced_change_ids": sorted(unplaced),
        "removed_change_ids": sorted(item["change_id"] for item in undone),
    }


















# ---------- LinkedIn OAuth ----------

































































# ---------- Google OAuth ----------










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










# ---------- Adam → Eve: recruiter interest ----------


@api_router.post("/internal/recruiter-interest", status_code=201)
async def internal_recruiter_interest(
    body: RecruiterInterestIn,
    authorization: str | None = Header(default=None),
):
    _configure_jobs_dependencies()
    return await _jobs_internal_recruiter_interest(body, authorization)


# ---------- Eve → Adam: candidate response ----------





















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

# ---------- Billing compatibility boundary ----------

_BILLING_IMPLEMENTATION_NAMES = (
    "_product_current_date",
    "_has_active_subscription",
    "_daily_job_limit_reached",
    "_claim_resume_fix_credits",
    "_ensure_candidate_billing_tables",
    "_razorpay_credentials",
    "_activate_candidate_subscription",
    "_get_resume_fix_credit_balance",
    "_validate_resume_fix_credit_claim",
    "_claim_resume_fix_entitlement",
    "_claim_daily_job_access",
)
_BILLING_DEFAULTS = {
    name: getattr(_billing_service, name) for name in _BILLING_IMPLEMENTATION_NAMES
}

def _configure_billing_dependencies() -> None:
    dependencies = {
        "SessionLocal": SessionLocal,
        "logger": logger,
        "_parse_raw_data": _parse_raw_data,
        "_get_candidate_row": _get_candidate_row,
        "_authorize_candidate": _authorize_candidate,
    }
    for _billing_name in _BILLING_IMPLEMENTATION_NAMES:
        _current = globals().get(_billing_name)
        _default = _BILLING_DEFAULTS[_billing_name]
        dependencies[_billing_name] = (
            _default
            if _current is _default or getattr(_current, "_billing_compatibility_default", False)
            else _current
        )
    for _billing_name in vars(_billing_service):
        if _billing_name.isupper() and _billing_name in globals():
            dependencies[_billing_name] = globals()[_billing_name]
    configure_billing_route_dependencies(dependencies)

def _billing_compatibility_delegate(name: str):
    def delegate(*args, **kwargs):
        _configure_billing_dependencies()
        return getattr(_billing_service, name)(*args, **kwargs)
    delegate.__name__ = name
    delegate._billing_compatibility_default = True
    return delegate

for _billing_name in _BILLING_IMPLEMENTATION_NAMES:
    globals()[_billing_name] = _billing_compatibility_delegate(_billing_name)

def _billing_route_delegate(name: str):
    async def delegate(*args, **kwargs):
        _configure_billing_dependencies()
        return await getattr(billing_router, name)(*args, **kwargs)
    delegate.__name__ = name
    return delegate

for _billing_route_name in (
    "apply_candidate_coupon",
    "create_candidate_billing_order",
    "verify_candidate_billing_payment",
    "razorpay_webhook",
    "get_candidate_billing",
    "claim_resume_fix_credits",
    "get_resume_fix_credit_balance",
):
    globals()[_billing_route_name] = _billing_route_delegate(_billing_route_name)

# ---------- Authentication compatibility boundary ----------

_AUTH_IMPLEMENTATION_NAMES = (
    "_runtime_environment",
    "_local_dev_auth_emails",
    "_validated_candidate_session_secret",
    "_issue_candidate_session_token",
    "_issue_google_registration_token",
    "_verify_google_registration_token",
    "_create_google_identity_or_resolve_winner",
    "_verify_candidate_session_token",
    "_authenticated_candidate_id",
    "_get_bearer_token",
    "_authorize_candidate",
    "_verify_document_view_session",
)
_AUTH_HELPER_NAMES = (
    "_oauth_lookup_hash",
    "_oauth_storage_error",
    "_create_oauth_transaction",
    "_consume_oauth_transaction",
    "_create_oauth_exchange",
    "_consume_oauth_exchange",
    "_cleanup_expired_oauth_transactions",
    "_schedule_oauth_cleanup",
    "_oauth_state_cookie_name",
    "_oauth_cookie_secure",
    "_oauth_state_response",
    "_consume_oauth_state",
    "_linkedin_token_error_category",
    "_linkedin_configuration_status",
    "_log_linkedin_configuration_status",
    "_validate_linkedin_configuration",
    "_exchange_linkedin_authorization_code",
    "_validate_linkedin_id_token",
    "_fetch_linkedin_userinfo",
    "_linkedin_profile_from_claims",
    "_find_or_create_linkedin_candidate",
    "_google_profile_from_userinfo",
    "_resolve_google_identity",
)

_AUTH_DEFAULTS = {name: getattr(_auth_service, name) for name in _AUTH_IMPLEMENTATION_NAMES}
_AUTH_DEFAULTS.update({name: getattr(_auth_service, name) for name in _AUTH_HELPER_NAMES})
for _auth_name in _AUTH_IMPLEMENTATION_NAMES:
    if _auth_name not in globals():
        globals()[_auth_name] = _AUTH_DEFAULTS[_auth_name]
for _auth_export_name, _auth_export_value in vars(_auth_service).items():
    if _auth_export_name.isupper() and _auth_export_name not in globals():
        globals()[_auth_export_name] = _auth_export_value


def _configure_auth_dependencies() -> None:
    dependencies = {
        "SessionLocal": SessionLocal,
        "_get_candidate_profile_payload": _get_candidate_profile_payload,
    }
    for _auth_name in _AUTH_IMPLEMENTATION_NAMES:
        _current = globals().get(_auth_name)
        _default = _AUTH_DEFAULTS[_auth_name]
        dependencies[_auth_name] = (
            _default
            if _current is _default or getattr(_current, "_auth_compatibility_default", False)
            else _current
        )
    for _auth_name in _AUTH_HELPER_NAMES:
        _current = globals().get(_auth_name)
        _default = _AUTH_DEFAULTS[_auth_name]
        dependencies[_auth_name] = (
            _default
            if _current is _default or getattr(_current, "_auth_compatibility_default", False)
            else _current
        )
    for _auth_name in vars(_auth_service):
        if _auth_name.isupper() and _auth_name in globals():
            dependencies[_auth_name] = globals()[_auth_name]
    configure_auth_route_dependencies(dependencies)


def _auth_route_delegate(name: str):
    async def delegate(*args, **kwargs):
        _configure_auth_dependencies()
        return await getattr(_auth_router_module, name)(*args, **kwargs)

    delegate.__name__ = name
    delegate.__doc__ = f"Compatibility delegate for app.auth.router.{name}."
    return delegate


for _auth_route_name in (
    "exchange_oauth_session",
    "local_development_login",
    "linkedin_init",
    "linkedin_callback",
    "google_init",
    "google_callback",
):
    globals()[_auth_route_name] = _auth_route_delegate(_auth_route_name)

for _auth_helper_name in _AUTH_HELPER_NAMES:
    if _auth_helper_name not in globals():
        globals()[_auth_helper_name] = _auth_early_delegate(_auth_helper_name)


def _configure_voice_dependencies() -> None:
    _voice_service.configure_dependencies(
        VoiceDependencies(
            logger=logger,
            session_local=SessionLocal,
            profile_cache=profile_cache,
            openai_client=openai_client,
            sarvam_model=SARVAM_MODEL,
            authorize_candidate=_authorize_candidate,
            get_bearer_token=_get_bearer_token,
            get_candidate_row=_get_candidate_row,
            issue_candidate_session_token=_issue_candidate_session_token,
            load_candidate_certificates=_load_candidate_certificates,
            parse_raw_data=_parse_raw_data,
            normalize_for_frontend=_normalize_for_frontend,
            merge_voice_into_profile=_merge_voice_into_profile,
            upsert_candidate_preferences=_upsert_candidate_preferences,
            increment_matching_profile_revision=_increment_matching_profile_revision,
            trigger_matching=_trigger_matching,
            save_voice_intake_resume=_save_voice_intake_resume,
            schedule_voice_intake_matching=_schedule_voice_intake_matching,
            schedule_matching_refresh_in_transaction=(
                _schedule_recommendation_refresh_retry_in_transaction
            ),
            sync_voice_ledger=_sync_voice_ledger,
            sync_profile_updates_to_ledger=_sync_profile_updates_to_ledger,
            extract_narrative_facts=_chat_service._parse_narrative_fact_proposals,
            persist_narrative_facts=_chat_service._persist_narrative_facts,
            build_voice_intake_resume_from_notes=_build_voice_intake_resume_from_notes,
            llm_analyze_intake=_llm_analyze_intake,
            extract_voice_info=_extract_voice_info,
            persist_voice_intake_profile_state=_persist_voice_intake_profile_state,
            voice_intake_timing=_voice_intake_timing,
            normalize_voice_notes=_normalize_voice_notes,
            voice_intake_gate=_voice_intake_gate,
            voice_intake_turn_pairs=_voice_intake_turn_pairs,
            voice_intake_turns_to_transcript=_voice_intake_turns_to_transcript,
            append_demonstrated_skill_evidence=_append_demonstrated_skill_evidence,
            clean_str=_clean_str,
            sanitize_profile_field_mapping=_sanitize_profile_field_mapping,
            normalize_candidate_opportunity_type=_normalize_candidate_opportunity_type,
            normalize_certifications=_normalize_certifications,
            normalize_employment_types=_normalize_employment_types,
            normalize_experience_text=_normalize_experience_text,
            normalize_preference_list=_normalize_preference_list,
            normalize_preferred_roles=_normalize_preferred_roles,
            is_open_ended_experience_value=_is_open_ended_experience_value,
            parse_experience_date=_parse_experience_date,
            detect_employment_gap=_detect_employment_gap,
            detect_correction_updates=_chat_service._detect_explicit_correction_updates,
            run_profile_ai=lambda candidate_id: _chat_service._run_eve_profile_ai_background(
                candidate_id, source="voice"
            ),
        )
    )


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
        run_profile_ai=lambda candidate_id: _chat_service._run_eve_profile_ai_background(
            candidate_id, source="resume"
        ),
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
    candidate_id: str, file_bytes: bytes, filename: str, application_context: dict[str, str] | None = None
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
        application_context=application_context,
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


ADAM_URL = _outbound_events_service.ADAM_URL


def _configure_notifications_dependencies() -> None:
    dependencies = {
        "SessionLocal": SessionLocal,
        "_authorize_candidate": _authorize_candidate,
        "_verify_candidate_session_token": _verify_candidate_session_token,
        "_get_bearer_token": _get_bearer_token,
        "_get_candidate_row": _get_candidate_row,
        "_verify_eve_token": _verify_eve_token,
        "_send_support_email": _send_support_email,
        "_build_support_email_text": _build_support_email_text,
        "resend": globals().get("resend"),
        "SUPPORT_EMAIL_TO": SUPPORT_EMAIL_TO,
        "logger": logger,
    }
    _notifications_service.configure_dependencies(dependencies)
    configure_notifications_route_dependencies(dependencies)


def _build_support_email_text(message: str) -> str:
    return _notifications_service._build_support_email_text(message)


async def _send_support_email(subject: str, message: str, candidate_email: str = "") -> None:
    _configure_notifications_dependencies()
    await _notifications_service._send_support_email(subject, message, candidate_email)


def _notification_route_delegate(name: str):
    async def delegate(*args, **kwargs):
        _configure_notifications_dependencies()
        return await getattr(__import__("app.notifications.router", fromlist=[name]), name)(*args, **kwargs)

    delegate.__name__ = name
    delegate.__doc__ = f"Compatibility delegate for app.notifications.router.{name}."
    return delegate


for _notification_route_name in (
    "candidate_help",
    "internal_candidate_notification",
    "get_candidate_notifications",
    "mark_notification_read",
):
    globals()[_notification_route_name] = _notification_route_delegate(_notification_route_name)

for _notification_schema_name in ("CandidateHelpRequest", "CandidateNotificationIn"):
    globals()[_notification_schema_name] = getattr(
        __import__("app.notifications.router", fromlist=[_notification_schema_name]),
        _notification_schema_name,
    )


def _configure_outbound_events_dependencies() -> None:
    dependencies = {
        "SessionLocal": SessionLocal,
        "_verify_eve_token": _verify_eve_token,
        "_attempt_delivery": _attempt_delivery,
        "logger": logger,
        "ADAM_INTERNAL_TOKEN": ADAM_INTERNAL_TOKEN,
        "ADAM_URL": globals().get("ADAM_URL", _outbound_events_service.ADAM_URL),
    }
    _outbound_events_service.configure_dependencies(dependencies)
    configure_outbound_events_route_dependencies(dependencies)


async def _attempt_delivery(eve_event_id: str) -> bool:
    _configure_outbound_events_dependencies()
    return await _outbound_events_service._attempt_delivery(eve_event_id)


def _outbound_route_delegate(name: str):
    async def delegate(*args, **kwargs):
        _configure_outbound_events_dependencies()
        return await getattr(__import__("app.outbound_events.router", fromlist=[name]), name)(*args, **kwargs)

    delegate.__name__ = name
    delegate.__doc__ = f"Compatibility delegate for app.outbound_events.router.{name}."
    return delegate


internal_candidate_response = _outbound_route_delegate("internal_candidate_response")
CandidateResponseIn = __import__("app.outbound_events.router", fromlist=["CandidateResponseIn"]).CandidateResponseIn
_RETRY_DELAYS = _outbound_events_service._RETRY_DELAYS
_MAX_ATTEMPTS = _outbound_events_service._MAX_ATTEMPTS


async def _ensure_schema() -> None:
    await _lifecycle_ensure_schema(
        SessionLocal,
        text,
        (
            CREATE_VOICE_INTAKES_TABLE,
            CREATE_VOICE_INTAKES_INDEX,
            CREATE_CANDIDATE_INTAKE_LEDGER,
            CREATE_CANDIDATE_INTAKE_LEDGER_EVENT_INDEX,
            CREATE_VAPI_EVENTS_TABLE,
            CREATE_VAPI_EVENTS_CALL_INDEX,
            ALTER_VOICE_INTAKES_ADD_CALL_ID,
            CREATE_VOICE_INTAKES_CALL_INDEX,
            ALTER_VAPI_EVENTS_ADD_RETRY,
            ALTER_CANDIDATES_ADD_RESUME_ERROR,
            ALTER_CANDIDATES_ADD_PARSING_STARTED_AT,
            CREATE_EVE_AI_STATE_TABLE,
            CREATE_EVE_AI_STATE_INDEX,
            ALTER_CANDIDATE_JOB_RECS_ADD_REASON,
            CREATE_DAILY_JOB_ACCESS_TABLE,
            CREATE_DAILY_JOB_ACCESS_INDEX,
            CREATE_RESUME_FIX_CREDITS_TABLE,
            CREATE_RESUME_FIX_CREDIT_BALANCES_TABLE,
            ALTER_RESUME_FIX_CREDITS_ADD_CONSUMED_AT,
            ALTER_RESUME_FIX_CREDITS_ADD_SOURCE,
            CREATE_RESUME_FIX_ENTITLEMENTS_TABLE,
            ALTER_RESUME_FIX_CLAIMS_ADD_ENTITLEMENT,
            ALTER_RESUME_FIX_CLAIMS_ADD_KIND,
            ALTER_RESUME_FIX_CLAIMS_ADD_COST,
            CREATE_RESUME_FIX_CREDITS_INDEX,
            CREATE_APPLICATION_RESUMES_TABLE,
            CREATE_APPLICATION_RESUMES_INDEX,
            CREATE_CHAT_SESSIONS_TABLE,
            CREATE_CHAT_SESSIONS_IDX,
            CREATE_PROFILE_CONFIRMATIONS_TABLE,
            CREATE_PROFILE_CONFIRMATIONS_IDX,
            CREATE_PROFILE_CONFIRMATIONS_UNIQUE_IDX,
            CREATE_CHAT_REQUESTS_TABLE,
            CREATE_CHAT_REQUESTS_IDX,
            ALTER_CHAT_REQUESTS_STAGE,
            ALTER_CHAT_REQUESTS_EDIT_PROGRESS,
            *_jobs_service.RECOMMENDATION_BATCHES_SCHEMA_STATEMENTS,
        ),
    )


def _configure_retry_worker_dependencies() -> None:
    _retry_worker_module.configure_dependencies(
        {
            "SessionLocal": SessionLocal,
            "_MAX_ATTEMPTS": _MAX_ATTEMPTS,
            "_attempt_delivery": _attempt_delivery,
            "_claim_due_recommendation_refreshes": _claim_due_recommendation_refreshes,
            "_get_candidate_row": _get_candidate_row,
            "_schedule_recommendation_refresh_retry": _schedule_recommendation_refresh_retry,
            "_complete_recommendation_refresh_retry": _complete_recommendation_refresh_retry,
            "_reschedule_contention_retry": _reschedule_contention_retry,
            "_fail_recommendation_refresh_retry": _fail_recommendation_refresh_retry,
            "_terminate_recommendation_refresh_retry": _terminate_recommendation_refresh_retry,
            "_trigger_matching": _trigger_matching,
            "_resume_stale_eve_runs": _eve_resume_stale_runs,
            "_reprocess_failed_voice_events": _reprocess_failed_voice_events,
            "_recover_stuck_resumes": _recover_stuck_resumes,
            "logger": logger,
        }
    )


def _configure_eve_runner_dependencies() -> None:
    from app.profile import eve_runner as _eve_runner

    _eve_runner.configure_dependencies(
        _eve_runner.EveRunnerDependencies(
            session_factory=SessionLocal,
            client=openai_client,
            model=SARVAM_MODEL,
            get_candidate_row=_get_candidate_row,
            increment_matching_profile_revision=_increment_matching_profile_revision,
            invalidate_profile_cache=profile_cache.invalidate,
        )
    )


async def _eve_resume_stale_runs() -> int:
    from app.profile import eve_runner as _eve_runner

    _configure_eve_runner_dependencies()
    return await _eve_runner.resume_stale_runs()


async def _recover_stuck_resumes() -> int:
    from app.resumes.service import recover_stuck_resume_processing

    return await recover_stuck_resume_processing(
        SessionLocal, _active_resume_background_candidates
    )


async def _reprocess_failed_voice_events() -> int:
    _configure_voice_dependencies()
    return await _voice_service.reprocess_failed_voice_events()


async def _retry_worker() -> None:
    _configure_retry_worker_dependencies()
    await _retry_worker_module.retry_worker()


def _start_scheduler() -> None:
    from app.job_ingestion.scheduler import start_scheduler

    start_scheduler()


def _stop_scheduler() -> None:
    from app.job_ingestion.scheduler import stop_scheduler

    stop_scheduler()


def _shutdown_durable_indexing() -> None:
    from app.job_ingestion.durable_indexing import shutdown_qdrant_executor

    shutdown_qdrant_executor()


async def _apply_migrations() -> None:
    from app.db.migrations import run_startup_migrations

    await run_startup_migrations(DATABASE_URL)


def _configure_lifecycle_dependencies() -> None:
    _configure_eve_runner_dependencies()
    _configure_retry_worker_dependencies()
    _lifecycle_middleware.configure_dependencies(
        {
            "_verify_candidate_session_token": _verify_candidate_session_token,
            "_get_bearer_token": _get_bearer_token,
            "_resume_rate_limited": _resume_rate_limited,
            "_resume_processing_semaphore": _resume_processing_semaphore,
            "_resume_processing_timeout_seconds": RESUME_PROCESSING_TIMEOUT_SECONDS,
            "_runtime_environment": _runtime_environment,
            "_production_environments": _PRODUCTION_ENVIRONMENTS,
        }
    )
    _lifecycle_runtime.configure_dependencies(
        {
            "_validated_candidate_session_secret": _validated_candidate_session_secret,
            "_local_testing_mode": LOCAL_TESTING_MODE,
            "_ensure_schema": _ensure_schema,
            "_apply_migrations": _apply_migrations,
            "_retry_worker": _retry_worker,
            "_start_scheduler": _start_scheduler,
            "_stop_scheduler": _stop_scheduler,
            "_shutdown_durable_indexing": _shutdown_durable_indexing,
        }
    )


async def on_startup() -> None:
    global _retry_worker_task
    _configure_lifecycle_dependencies()
    await _lifecycle_runtime.on_startup()
    _retry_worker_task = _lifecycle_runtime.get_retry_worker_task()


async def on_shutdown() -> None:
    global _retry_worker_task
    _configure_lifecycle_dependencies()
    _lifecycle_runtime.set_retry_worker_task(_retry_worker_task)
    await _lifecycle_runtime.on_shutdown()
    _retry_worker_task = _lifecycle_runtime.get_retry_worker_task()


reject_empty_voice_transcript_early = _lifecycle_middleware.reject_empty_voice_transcript_early
protect_resume_processing = _lifecycle_middleware.protect_resume_processing
enforce_candidate_route_ownership = _lifecycle_middleware.enforce_candidate_route_ownership
add_security_headers = _lifecycle_middleware.add_security_headers


_configure_notifications_dependencies()
_configure_outbound_events_dependencies()


_JOBS_HELPER_NAMES = (
    "_application_resume_company_identity",
    "_application_resume_filename",
    "_application_resume_storage_key",
    "_resolve_application_resume_storage_key",
    "_resolve_application_resume_path",
    "_application_resume_path",
    "_job_required_skills",
    "_candidate_profile_skills",
    "_extract_required_skills_from_jd",
    "_job_missing_requirements",
    "_get_job_match_improvement_row",
    "_schedule_recommendation_refresh_retry",
    "_schedule_recommendation_refresh_retry_in_transaction",
    "_claim_due_recommendation_refreshes",
    "_complete_recommendation_refresh_retry",
    "_reschedule_contention_retry",
    "_fail_recommendation_refresh_retry",
    "_terminate_recommendation_refresh_retry",
)
_JOBS_ROUTE_NAMES = (
    "update_job_search_status",
    "download_application_resume",
    "get_opportunities",
    "respond_to_opportunity",
    "get_candidate_jobs",
    "get_job_match_improvement",
    "improve_job_match",
    "get_tracked_jobs",
    "track_job",
    "untrack_job",
    "view_job",
    "dismiss_job",
    "apply_job",
)
_JOBS_DEFAULTS = {name: getattr(_jobs_service, name) for name in _JOBS_HELPER_NAMES}
_force_recommendation_refresh = _jobs_service.force_recommendation_refresh


def _configure_jobs_dependencies() -> None:
    dependencies = {
        "SessionLocal": SessionLocal,
        "logger": logger,
        "_parse_raw_data": _parse_raw_data,
        "_normalize_skills": _normalize_skills,
        "_candidate_storage_dir": _candidate_storage_dir,
        "_resolve_candidate_document_path": _resolve_candidate_document_path,
        "_get_candidate_row": _get_candidate_row,
        "_authorize_candidate": _authorize_candidate,
        "_effective_profile_strength_percent": _effective_profile_strength_percent,
        "_is_candidate_resume_path": _is_candidate_resume_path,
        "_clean_str": _clean_str,
        "_get_candidate_profile_payload": _get_candidate_profile_payload,
        "_resume_editor_payload": _resume_editor_payload,
        "_save_resume_editor_updates": _save_resume_editor_updates,
        "_save_recommendation_resume_updates": _save_recommendation_resume_updates,
        "_get_job_match_improvement": globals().get("get_job_match_improvement"),
        "_trigger_matching": _trigger_matching,
        "_force_recommendation_refresh": _force_recommendation_refresh,
        "_validate_resume_fix_credit_claim": _validate_resume_fix_credit_claim,
        "_voice_intake_completed_for_matching": _voice_intake_completed_for_matching,
        "_has_active_subscription": _has_active_subscription,
        "_claim_daily_job_access": _claim_daily_job_access,
        "_product_current_date": _product_current_date,
        "_attempt_delivery": _attempt_delivery,
    }
    for name in _JOBS_HELPER_NAMES:
        current = globals().get(name)
        default = _JOBS_DEFAULTS[name]
        dependencies[name] = (
            default
            if current is default or getattr(current, "_jobs_compatibility_default", False)
            else current
        )
    _jobs_service.configure_dependencies(dependencies)
    configure_jobs_route_dependencies(dependencies)
    configure_recruiter_interest_dependencies(
        RecruiterInterestDependencies(
            session_local=SessionLocal,
            verify_eve_token=_verify_eve_token,
            logger=logger,
        )
    )


def _jobs_compatibility_delegate(name: str):
    def delegate(*args, **kwargs):
        _configure_jobs_dependencies()
        return getattr(_jobs_service, name)(*args, **kwargs)

    delegate.__name__ = name
    delegate.__doc__ = f"Compatibility delegate for app.jobs.service.{name}."
    delegate._jobs_compatibility_default = True
    return delegate


for _jobs_helper_name in _JOBS_HELPER_NAMES:
    globals()[_jobs_helper_name] = _jobs_compatibility_delegate(_jobs_helper_name)


def _jobs_route_delegate(name: str):
    async def delegate(*args, **kwargs):
        _configure_jobs_dependencies()
        return await getattr(_jobs_router_module, name)(*args, **kwargs)

    delegate.__name__ = name
    delegate.__doc__ = f"Compatibility delegate for app.jobs.router.{name}."
    return delegate


for _jobs_route_name in _JOBS_ROUTE_NAMES:
    globals()[_jobs_route_name] = _jobs_route_delegate(_jobs_route_name)

for _jobs_schema_name in (
    "JobSearchStatusRequest",
    "JobMatchImprovementRequest",
    "OpportunityResponseIn",
    "JobDismissRequest",
):
    globals()[_jobs_schema_name] = getattr(_jobs_router_module, _jobs_schema_name)

for _jobs_export_name, _jobs_export_value in vars(_jobs_service).items():
    if _jobs_export_name.isupper():
        globals()[_jobs_export_name] = _jobs_export_value

# Compatibility note: the authoritative retry claim uses the
# candidate_recommendation_refresh_retries table and PostgreSQL's FOR UPDATE SKIP LOCKED
# in app.jobs.service; newer revisions use superseded_by_newer_revision
# semantics there. server.py intentionally retains no duplicate implementation.


def _configure_chat_dependencies() -> None:
    _chat_service.configure_dependencies(
        ChatDependencies(
            logger=logger,
            session_local=SessionLocal,
            profile_cache=profile_cache,
            openai_client=openai_client,
            sarvam_model=SARVAM_MODEL,
            validation_error=ValidationError,
            country_code=country_code,
            candidate_visible_where=candidate_visible_where,
            extract_profile_field=extract_profile_field,
            authenticated_candidate_id=_authenticated_candidate_id,
            authorize_candidate=_authorize_candidate,
            get_candidate_row=_get_candidate_row,
            get_candidate_profile_payload=_get_candidate_profile_payload,
            apply_profile_updates=_apply_profile_updates,
            apply_profile_updates_in_transaction=_profile_apply_profile_updates_in_transaction,
            profile_update_transaction=_profile_update_transaction,
            effective_profile_strength_percent=_effective_profile_strength_percent,
            parse_raw_data=_parse_raw_data,
            normalize_for_frontend=_normalize_for_frontend,
            normalize_profile_text=_normalize_profile_text,
            normalize_profile_key=_normalize_profile_key,
            normalize_skills=_normalize_skills,
            normalize_certifications=_normalize_certifications,
            normalize_experience_text=_normalize_experience_text,
            normalize_preference_list=_normalize_preference_list,
            normalize_preferred_roles=_normalize_preferred_roles,
            normalize_projects=_normalize_projects,
            merge_skills=_merge_skills,
            merge_certifications=_merge_certifications,
            merge_projects=_merge_projects,
            candidate_certification_sources=_candidate_certification_sources,
            existing_profile_list=_existing_profile_list,
            duplicate_profile_record=_duplicate_profile_record,
            duplicate_profile_update=_duplicate_profile_update,
            education_level=_education_level,
            same_education_level=_same_education_level,
            experience_text_matches=_experience_text_matches,
            parse_experience_window=_parse_experience_window,
            timeline_collision=_timeline_collision,
            is_open_ended_experience_value=_is_open_ended_experience_value,
            detect_employment_gap=_detect_employment_gap,
            employment_gap_answered=_employment_gap_answered,
            clean_str=_clean_str,
            authoritative_chat_topic=_authoritative_chat_topic,
            build_authoritative_missing_questions=_build_authoritative_missing_questions,
            build_voice_intake_resume=_build_voice_intake_resume,
            load_intake_ledger=_load_intake_ledger,
            sync_profile_updates_to_ledger=_sync_profile_updates_to_ledger,
            record_intake_question_state=_record_intake_question_state,
            advance_voice_intake_from_chat=_advance_voice_intake_from_chat,
            voice_intake_completed_for_matching=_voice_intake_completed_for_matching,
            trigger_matching=_trigger_matching,
            schedule_matching_refresh=_schedule_recommendation_refresh_retry,
            certification_extraction_updates=_certification_extraction_updates,
            certification_question=_certification_question,
            education_duplicate=_education_duplicate,
            education_extraction_updates=_education_extraction_updates,
            education_question=_education_question,
            skills_extraction_updates=_skills_extraction_updates,
            skills_question=_skills_question,
            obvious_certification_duplicate=_obvious_certification_duplicate,
            obvious_education_duplicate=_obvious_education_duplicate,
            obvious_skill_duplicate=_obvious_skill_duplicate,
            stable_intake_topic=_stable_intake_topic,
            log_sarvam_chat_diagnostic=_log_sarvam_chat_diagnostic,
            log_sarvam_chat_exception=_log_sarvam_chat_exception,
            load_chat_window=_load_chat_window,
            save_chat_window=_save_chat_window,
            build_profile_context=_build_profile_context,
            missing_canonical_preference_fields=_missing_canonical_preference_fields,
            persist_chat_profile_update_background=_persist_chat_profile_update_background,
            record_demonstrated_skill_usage=_record_demonstrated_skill_usage,
        )
    )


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
    "ProfileOperation",
    "EveChatDecision",
):
    globals()[_chat_export_name] = getattr(_chat_service, _chat_export_name)

_configure_chat_dependencies()
_configure_jobs_dependencies()
_configure_auth_dependencies()
_configure_billing_dependencies()
_configure_voice_dependencies()
_configure_resume_route_dependencies()
_configure_storage_route_dependencies()
configure_profile_route_dependencies(_profile_route_dependencies())
_configure_lifecycle_dependencies()
app.on_event("startup")(on_startup)
app.on_event("shutdown")(on_shutdown)
app.middleware("http")(_lifecycle_middleware.reject_empty_voice_transcript_early)
app.middleware("http")(_lifecycle_middleware.protect_resume_processing)
app.middleware("http")(_lifecycle_middleware.enforce_candidate_route_ownership)
app.middleware("http")(_lifecycle_middleware.attach_candidate_session_header)
app.middleware("http")(_lifecycle_middleware.add_security_headers)
api_router.include_router(resume_router)
api_router.include_router(auth_router)
api_router.include_router(recruiter_router)
api_router.include_router(billing_router)
api_router.include_router(chat_router)
api_router.include_router(jobs_router)
api_router.include_router(notifications_router)
api_router.include_router(outbound_events_router)
api_router.include_router(voice_router)
api_router.include_router(profile_router)


@app.get("/health", include_in_schema=False)
async def health() -> dict[str, str]:
    """Answers only once startup, including migrations, has finished.

    Railway's healthcheck path: a deploy whose migrations fail never becomes
    healthy, so the previous deployment keeps serving.
    """
    return {"status": "ok"}


app.include_router(storage_router)
app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "X-Total-Matching-Jobs"],
)

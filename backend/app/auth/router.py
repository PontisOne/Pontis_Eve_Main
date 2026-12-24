"""FastAPI routes for authentication and OAuth exchanges."""

import logging
import base64
import hashlib
import httpx
import json
import os
import secrets
import urllib.parse
import uuid
from typing import Any

import profile_cache
from fastapi import APIRouter, Cookie, Form, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import text
from . import service as _service

logger = logging.getLogger(__name__)
router = APIRouter()

def configure_dependencies(dependencies: dict[str, Any]) -> None:
    """Refresh server-owned callbacks while keeping route logic here."""
    _service.configure_dependencies(dependencies)
    for name, value in dependencies.items():
        if name.startswith("_") or name.isupper() or name == "SessionLocal":
            globals()[name] = value

for _name in dir(_service):
    if _name.startswith("_") or _name.isupper():
        globals().setdefault(_name, getattr(_service, _name))

@router.post("/auth/session/exchange")
async def exchange_oauth_session(exchange_code: str = Form(...)):
    session = await _consume_oauth_exchange(exchange_code)
    response = JSONResponse(
        {
            key: value
            for key, value in session.items()
            if key not in {"candidate_token", "google_registration_token"}
        }
    )
    candidate_token = session.get("candidate_token")
    if candidate_token:
        _set_candidate_session_cookie(response, candidate_token)
    registration_token = session.get("google_registration_token")
    if registration_token:
        _set_google_registration_cookie(response, registration_token)
    return response

@router.post("/auth/local-development")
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
    candidate_token = _issue_candidate_session_token(candidate_id)
    response = JSONResponse({
        "candidate_id": candidate_id,
        "profile": profile,
        "needs_onboarding": needs_onboarding,
        "is_first_time": is_first_time,
    })
    _set_candidate_session_cookie(response, candidate_token)
    return response

async def _application_context(source: str | None, job_id: str | None) -> dict[str, str] | None:
    if source not in {"linkedin", "recruiter_link"} or not job_id:
        return None
    try:
        async with SessionLocal() as db:
            result = await db.execute(text("SELECT id FROM job_descriptions WHERE id = CAST(:job_id AS uuid) LIMIT 1"), {"job_id": job_id})
            if not result.first():
                raise HTTPException(status_code=400, detail="This job is no longer available.")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid job application context.") from exc
    return {"source": source, "job_id": job_id, "expires_at": None}

async def _persist_application_context(candidate_id: str | None, context: dict | None) -> None:
    if not candidate_id or not context:
        return
    async with SessionLocal() as db:
        await db.execute(text("""
            UPDATE candidates
            SET raw_data = jsonb_set(COALESCE(raw_data, '{}'::jsonb),
                '{linkedin_apply_context}', CAST(:context AS jsonb) || jsonb_build_object('expires_at', to_char(now() + interval '30 days', 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"')), true),
                updated_at = now()
            WHERE id = :candidate_id
        """), {"candidate_id": candidate_id, "context": json.dumps(context)})
        await db.commit()
    # A copy cached before this sign-in would hide the job they came for.
    await profile_cache.invalidate(candidate_id)

@router.get("/auth/linkedin/login")
async def linkedin_init(source: str | None = None, job_id: str | None = None):
    _validate_linkedin_configuration()
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    # This is a confidential web-client flow. Native LinkedIn PKCE uses a
    # separate authorization endpoint and is not mixed into this request.
    transaction_secret = json.dumps({"nonce": nonce, "application_context": await _application_context(source, job_id)})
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

@router.get("/auth/linkedin/callback")
async def linkedin_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
    linkedin_oauth_state: str | None = Cookie(default=None),
):
    request_id = str(uuid.uuid4())
    stage = "configuration"
    logger.info(
        "LinkedIn callback received request_id=%s has_code=%s has_state=%s has_error=%s",
        request_id,
        bool(code),
        bool(state),
        bool(error),
    )
    try:
        _validate_linkedin_configuration()
        stage = "state_consumption"
        transaction_id, transaction_secret = await _consume_oauth_transaction(
            "linkedin", state, linkedin_oauth_state
        )
        error_redirect = f"{FRONTEND_URL}/?auth_error=linkedin_cancelled"
        if error:
            logger.info(
                "LinkedIn authorization declined request_id=%s category=%s",
                request_id,
                "access_denied" if error == "access_denied" else "provider_error",
            )
            response = RedirectResponse(url=error_redirect, status_code=302)
            _consume_oauth_state(response, "linkedin")
            return response
        if not code:
            raise HTTPException(
                status_code=400, detail="LinkedIn authorization code is missing."
            )
        stage = "transaction_secret"
        try:
            transaction_data = json.loads(transaction_secret)
            nonce = transaction_data["nonce"]
        except (TypeError, ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail="Invalid OAuth exchange.") from exc
        stage = "token_exchange"
        token_payload = await _exchange_linkedin_authorization_code(code)
        logger.info("LinkedIn token exchange succeeded request_id=%s", request_id)
        stage = "id_token_validation"
        claims = await _validate_linkedin_id_token(token_payload["id_token"], nonce)
        logger.info("LinkedIn ID token accepted request_id=%s", request_id)
        if not _linkedin_profile_from_claims(claims)["email"]:
            stage = "userinfo_fetch"
            userinfo = await _fetch_linkedin_userinfo(token_payload.get("access_token"))
            if userinfo.get("sub") != claims.get("sub"):
                raise HTTPException(
                    status_code=400, detail="LinkedIn identity validation failed."
                )
            claims = {
                **claims,
                **{
                    key: userinfo[key]
                    for key in ("email", "email_verified", "name", "picture")
                    if key in userinfo
                },
            }
            logger.info(
                "LinkedIn UserInfo accepted request_id=%s email_claim_present=%s email_verified=%s",
                request_id,
                bool(claims.get("email")),
                claims.get("email_verified") is True,
            )
        stage = "identity_resolution"
        candidate_id, needs_onboarding, is_first_time = await _find_or_create_linkedin_candidate(claims)
        logger.info(
            "LinkedIn identity resolved request_id=%s candidate_present=%s needs_onboarding=%s first_time=%s",
            request_id,
            bool(candidate_id),
            needs_onboarding,
            is_first_time,
        )
        profile = _linkedin_profile_from_claims(claims)
        await _persist_application_context(candidate_id, transaction_data.get("application_context"))

        stage = "session_creation"
        candidate_token = (
            _issue_candidate_session_token(candidate_id) if candidate_id else ""
        )
        stage = "exchange_creation"
        exchange_code = await _create_oauth_exchange(
            transaction_id,
            {
                "candidate_id": candidate_id,
                "candidate_token": candidate_token,
                "profile": profile,
                "needs_onboarding": needs_onboarding,
                "is_first_time": is_first_time,
                "application_context": transaction_data.get("application_context"),
            },
        )
        redirect_url = (
            f"{FRONTEND_URL}/?exchange_code={urllib.parse.quote(exchange_code)}"
        )
        response = RedirectResponse(url=redirect_url, status_code=302)
        _consume_oauth_state(response, "linkedin")
        logger.info("LinkedIn callback succeeded request_id=%s", request_id)
        return response
    except HTTPException as exc:
        logger.warning(
            "LinkedIn callback failed request_id=%s stage=%s status=%s exception_type=%s",
            request_id,
            stage,
            exc.status_code,
            type(exc).__name__,
        )
        raise
    except Exception as exc:
        logger.exception(
            "LinkedIn callback failed request_id=%s stage=%s exception_type=%s",
            request_id,
            stage,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=502,
            detail="LinkedIn sign-in could not be completed.",
        ) from exc

@router.get("/auth/google/init")
async def google_init(redirect: bool = True, source: str | None = None, job_id: str | None = None):
    _validate_google_configuration(
        GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REDIRECT_URI
    )
    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    application_context = await _application_context(source, job_id)
    await _create_oauth_transaction("google", state, json.dumps({"verifier": code_verifier, "application_context": application_context}))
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

@router.get("/auth/google/callback")
async def google_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
    google_oauth_state: str | None = Cookie(default=None),
):
    request_id = str(uuid.uuid4())
    stage = "configuration"
    logger.info(
        "Google callback received request_id=%s has_code=%s has_state=%s has_error=%s",
        request_id,
        bool(code),
        bool(state),
        bool(error),
    )
    try:
        _validate_google_configuration(
            GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REDIRECT_URI
        )
        stage = "state_consumption"
        transaction_id, transaction_secret = await _consume_oauth_transaction(
            "google", state, google_oauth_state
        )
        try:
            transaction_data = json.loads(transaction_secret)
            code_verifier = transaction_data["verifier"]
        except (TypeError, ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail="Invalid OAuth exchange.") from exc
        if error:
            logger.info(
                "Google authorization declined request_id=%s category=%s",
                request_id,
                "access_denied" if error == "access_denied" else "provider_error",
            )
            response = RedirectResponse(
                url=f"{FRONTEND_URL}/?auth_error=google_cancelled", status_code=302
            )
            _consume_oauth_state(response, "google")
            return response
        if not code:
            raise HTTPException(status_code=400, detail="Google authorization code is missing.")

        stage = "token_exchange"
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
            logger.info("Google token exchange succeeded request_id=%s", request_id)

            stage = "userinfo_fetch"
            userinfo_resp = await client.get(
                "https://www.googleapis.com/oauth2/v3/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if userinfo_resp.status_code != 200:
                raise HTTPException(status_code=400, detail="Failed to fetch Google profile.")
            try:
                userinfo = userinfo_resp.json()
            except (ValueError, TypeError) as exc:
                raise HTTPException(
                    status_code=400, detail="Google identity response is invalid."
                ) from exc

        stage = "identity_validation"
        profile = _google_profile_from_userinfo(userinfo)
        stage = "identity_resolution"
        candidate_id, candidate_needs_onboarding, is_first_time = await _resolve_google_identity(profile)
        registration_blocked = (
            not candidate_id
            and not candidate_needs_onboarding
            and not profile.get("email")
        )
        needs_onboarding = candidate_needs_onboarding and not registration_blocked
        await _persist_application_context(candidate_id, transaction_data.get("application_context"))
        account_linking_required = False

        test_email = os.environ.get("TEST_CANDIDATE_EMAIL", "").strip()
        if test_email and (profile.get("email") or "").strip().lower() == test_email.lower():
            needs_onboarding = True

        stage = "session_creation"
        candidate_token = _issue_candidate_session_token(candidate_id) if candidate_id else ""
        google_registration_token = ""
        if needs_onboarding and profile.get("email"):
            google_registration_token = _issue_google_registration_token(
                profile["google_id"], profile["email"]
            )
        stage = "exchange_creation"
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
                "application_context": transaction_data.get("application_context"),
            },
        )
        response = RedirectResponse(
            url=f"{FRONTEND_URL}/?exchange_code={urllib.parse.quote(exchange_code)}",
            status_code=302,
        )
        _consume_oauth_state(response, "google")
        logger.info("Google callback succeeded request_id=%s", request_id)
        return response
    except HTTPException as exc:
        logger.warning(
            "Google callback failed request_id=%s stage=%s status=%s exception_type=%s",
            request_id,
            stage,
            exc.status_code,
            type(exc).__name__,
        )
        raise
    except Exception as exc:
        logger.exception(
            "Google callback failed request_id=%s stage=%s exception_type=%s",
            request_id,
            stage,
            type(exc).__name__,
        )
        raise HTTPException(status_code=502, detail="Google sign-in could not be completed.") from exc

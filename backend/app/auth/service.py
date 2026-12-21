"""Authentication, OAuth and candidate-session ownership."""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import urllib.parse
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import jwt as pyjwt
from fastapi import HTTPException
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

logger = logging.getLogger(__name__)

_PRODUCTION_ENVIRONMENTS = {"production", "prod"}
_DEVELOPMENT_ENVIRONMENTS = {"development", "dev", "local"}
SessionLocal = None
_get_candidate_profile_payload = None


class CandidateAuthPayload(BaseModel):
    candidate_id: str

def configure_dependencies(dependencies: dict[str, Any]) -> None:
    """Bind shared infrastructure and callbacks without importing server."""
    names = {
        "SessionLocal",
        "_get_candidate_profile_payload",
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
        "_has_wrapping_quotes",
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
        "_find_or_create_local_candidate",
        "_linkedin_token_error_category",
        "_linkedin_configuration_status",
        "_log_linkedin_configuration_status",
        "_validate_linkedin_configuration",
        "_exchange_linkedin_authorization_code",
        "_validate_linkedin_id_token",
        "_linkedin_profile_from_claims",
        "_find_or_create_linkedin_candidate",
        "_google_profile_from_userinfo",
        "_resolve_google_identity",
    }
    names.update(name for name in dependencies if name.isupper())
    for name in names:
        if name in dependencies:
            globals()[name] = dependencies[name]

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

def _issue_candidate_session_token(candidate_id: str) -> str:
    signing_secret = _validated_candidate_session_secret()
    now = int(datetime.now(UTC).timestamp())
    payload = {
        "sub": candidate_id,
        "iat": now,
        "exp": now + CANDIDATE_SESSION_TTL_SECONDS,
        "scope": "candidate",
    }
    return pyjwt.encode(payload, signing_secret, algorithm="HS256")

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
        payload = pyjwt.decode(token, signing_secret, algorithms=["HS256"])
    except pyjwt.PyJWTError:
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
        payload = pyjwt.decode(token, signing_secret, algorithms=["HS256"])
    except pyjwt.PyJWTError:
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

_LINKEDIN_CLIENT_ID_RAW = os.environ.get("LINKEDIN_CLIENT_ID", "")

_LINKEDIN_CLIENT_SECRET_RAW = os.environ.get("LINKEDIN_CLIENT_SECRET", "")

_LINKEDIN_REDIRECT_URI_RAW = os.environ.get("LINKEDIN_REDIRECT_URI", "")

def _has_wrapping_quotes(value: str) -> bool:
    return len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}

LINKEDIN_CLIENT_ID = _LINKEDIN_CLIENT_ID_RAW.strip()

LINKEDIN_CLIENT_SECRET = _LINKEDIN_CLIENT_SECRET_RAW.strip()

LINKEDIN_REDIRECT_URI = _LINKEDIN_REDIRECT_URI_RAW.strip()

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

def _set_candidate_session_cookie(response: Any, token: str) -> None:
    response.set_cookie(
        key="eve_candidate_session",
        value=token,
        max_age=CANDIDATE_SESSION_TTL_SECONDS,
        httponly=True,
        secure=_oauth_cookie_secure(),
        samesite="lax",
        path="/",
    )


def _set_google_registration_cookie(response: Any, token: str) -> None:
    response.set_cookie(
        key="eve_google_registration",
        value=token,
        max_age=GOOGLE_REGISTRATION_TTL_SECONDS,
        httponly=True,
        secure=_oauth_cookie_secure(),
        samesite="lax",
        path="/api/onboarding",
    )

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

async def _insert_default_candidate_preferences(db: Any, candidate_id: str) -> None:
    await db.execute(
        text("""
            INSERT INTO candidate_preferences
                (id, candidate_id, open_to_opportunities, created_at, updated_at)
            VALUES (:id, :candidate_id, TRUE, now(), now())
        """),
        {"id": str(uuid.uuid4()), "candidate_id": candidate_id},
    )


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
        await _insert_default_candidate_preferences(db, candidate_id)
        await db.commit()
        return candidate_id, True, True

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")

GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")

GOOGLE_REDIRECT_URI = os.environ.get(
    "GOOGLE_REDIRECT_URI", "http://localhost:3000/auth/google/callback"
)


def _validate_google_configuration(
    client_id: str | None = None,
    client_secret: str | None = None,
    redirect_uri: str | None = None,
) -> None:
    client_id = GOOGLE_CLIENT_ID if client_id is None else client_id
    client_secret = GOOGLE_CLIENT_SECRET if client_secret is None else client_secret
    redirect_uri = GOOGLE_REDIRECT_URI if redirect_uri is None else redirect_uri
    if not client_id or not client_secret or not redirect_uri:
        logger.error(
            "Google OAuth configuration incomplete client_id_configured=%s "
            "client_secret_configured=%s redirect_uri_configured=%s",
            bool(client_id),
            bool(client_secret),
            bool(redirect_uri),
        )
        raise HTTPException(status_code=503, detail="Google OAuth is not configured.")
    parsed = urllib.parse.urlparse(redirect_uri)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.fragment:
        raise HTTPException(status_code=503, detail="Google OAuth is not configured.")
    if _runtime_environment() in _PRODUCTION_ENVIRONMENTS and parsed.scheme != "https":
        raise HTTPException(
            status_code=503, detail="Google OAuth is not configured securely."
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

LINKEDIN_USERINFO_ENDPOINT = "https://api.linkedin.com/v2/userinfo"


async def _fetch_linkedin_userinfo(access_token: str) -> dict[str, Any]:
    """Fetch optional identity claims that LinkedIn may omit from the ID token."""
    if not isinstance(access_token, str) or not access_token:
        raise HTTPException(status_code=502, detail="LinkedIn profile lookup failed.")
    request_id = str(uuid.uuid4())
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                LINKEDIN_USERINFO_ENDPOINT,
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except httpx.RequestError as exc:
        logger.warning(
            "LinkedIn UserInfo request failed request_id=%s exception_type=%s",
            request_id,
            type(exc).__name__,
        )
        raise HTTPException(status_code=502, detail="LinkedIn profile lookup failed.") from exc
    if response.status_code != 200:
        logger.warning(
            "LinkedIn UserInfo rejected request_id=%s upstream_status=%s",
            request_id,
            response.status_code,
        )
        raise HTTPException(status_code=502, detail="LinkedIn profile lookup failed.")
    try:
        payload = response.json()
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=502, detail="LinkedIn profile lookup failed.") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=502, detail="LinkedIn profile lookup failed.")
    return payload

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
    if not profile["email"]:
        logger.warning(
            "LinkedIn identity rejected category=missing_verified_email subject_present=%s",
            bool(subject),
        )
        raise HTTPException(
            status_code=400,
            detail="LinkedIn did not provide a verified email address. Please use a LinkedIn account with a verified email.",
        )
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
                (id, name, auth_name, display_name, display_name_source, email, source, created_by_source, updated_by_source,
                 parsing_status, created_at, updated_at)
            VALUES
                (:id, :name, :name, :name, 'auth', :email, 'eve', 'linkedin_oidc', 'linkedin_oidc',
                 'pending', now(), now())
        """),
            {
                "id": candidate_id,
                "name": profile["name"] or None,
                "email": profile["email"],
            },
        )
        await _insert_default_candidate_preferences(db, candidate_id)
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
                    (id, name, auth_name, display_name, display_name_source, email, source, created_by_source, updated_by_source,
                     parsing_status, created_at, updated_at)
                VALUES
                    (:id, :name, :name, :name, 'auth', :email, 'eve', 'google_oidc', 'google_oidc',
                     'pending', now(), now())
            """),
            {
                "id": candidate_id,
                "name": profile.get("name") or None,
                "email": profile["email"],
            },
        )
        await _insert_default_candidate_preferences(db, candidate_id)
        resolved_id, created = await _create_google_identity_or_resolve_winner(
            db,
            candidate_id=candidate_id,
            subject=profile["google_id"],
            verified_email=profile["email"],
        )
        await db.commit()
        return resolved_id, True, created

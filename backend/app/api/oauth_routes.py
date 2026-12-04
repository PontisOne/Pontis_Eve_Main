"""HTTP routes for OAuth and local-development authentication."""

from dataclasses import dataclass
import base64
import hashlib
import json
import os
import secrets
import urllib.parse
from typing import Any, Awaitable, Callable

import httpx
from fastapi import APIRouter, Cookie, Form, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse


@dataclass(frozen=True)
class OAuthRouteDependencies:
    consume_exchange: Callable[[str], Awaitable[dict[str, Any]]]
    create_transaction: Callable[[str, str, str], Awaitable[str]]
    consume_transaction: Callable[[str, str | None, str | None], Awaitable[tuple[str, str]]]
    create_exchange: Callable[[str, dict[str, Any]], Awaitable[str]]
    validate_linkedin_configuration: Callable[[], None]
    exchange_linkedin_code: Callable[[str], Awaitable[dict[str, Any]]]
    validate_linkedin_id_token: Callable[[str, str], Awaitable[dict[str, Any]]]
    linkedin_profile_from_claims: Callable[[dict[str, Any]], dict[str, Any]]
    find_or_create_linkedin_candidate: Callable[[dict[str, Any]], Awaitable[tuple[str, bool]]]
    google_profile_from_userinfo: Callable[[Any], dict[str, Any]]
    resolve_google_identity: Callable[[dict[str, Any]], Awaitable[tuple[str | None, bool]]]
    find_or_create_local_candidate: Callable[[str], Awaitable[tuple[str, bool]]]
    get_candidate_profile_payload: Callable[[str], Awaitable[dict[str, Any]]]
    issue_candidate_session_token: Callable[[str], str]
    issue_google_registration_token: Callable[[str, str], str]
    runtime_environment: Callable[[], str]
    development_environments: frozenset[str]
    local_dev_auth_emails: Callable[[], set[str]]
    google_client_id: Callable[[], str]
    google_client_secret: Callable[[], str]
    google_redirect_uri: Callable[[], str]
    linkedin_client_id: Callable[[], str]
    linkedin_redirect_uri: Callable[[], str]
    frontend_url: Callable[[], str]
    oauth_state_ttl_seconds: Callable[[], int]
    oauth_cookie_secure: Callable[[], bool]
    logger: Any
    http_client: Callable[..., Any]
    random_urlsafe: Callable[[int], str] = secrets.token_urlsafe


def _cookie_name(provider: str) -> str:
    return f"{provider}_oauth_state"


def _delete_state_cookie(response: RedirectResponse, provider: str, deps: OAuthRouteDependencies) -> None:
    response.delete_cookie(
        key=_cookie_name(provider), path=f"/api/auth/{provider}",
        secure=deps.oauth_cookie_secure(), httponly=True, samesite="lax",
    )


def _state_response(provider: str, state: str, payload: dict[str, Any], deps: OAuthRouteDependencies) -> JSONResponse:
    response = JSONResponse(payload)
    response.set_cookie(
        key=_cookie_name(provider), value=state,
        max_age=deps.oauth_state_ttl_seconds(), httponly=True,
        secure=deps.oauth_cookie_secure(), samesite="lax",
        path=f"/api/auth/{provider}",
    )
    return response


async def session_exchange(exchange_code: str, deps: OAuthRouteDependencies):
    return await deps.consume_exchange(exchange_code)


async def local_development_login(email: str, deps: OAuthRouteDependencies):
    if deps.runtime_environment() not in deps.development_environments:
        raise HTTPException(status_code=404, detail="Not found.")
    normalized_email = email.strip().casefold()
    if not normalized_email or normalized_email not in deps.local_dev_auth_emails():
        raise HTTPException(
            status_code=403,
            detail="Local development login is not enabled for this email.",
        )
    candidate_id, needs_onboarding = await deps.find_or_create_local_candidate(normalized_email)
    profile = await deps.get_candidate_profile_payload(candidate_id)
    profile["candidate_token"] = deps.issue_candidate_session_token(candidate_id)
    return {
        "candidate_id": candidate_id,
        "candidate_token": profile.pop("candidate_token"),
        "profile": profile,
        "needs_onboarding": needs_onboarding,
    }


async def linkedin_init(deps: OAuthRouteDependencies):
    deps.validate_linkedin_configuration()
    state = deps.random_urlsafe(32)
    nonce = deps.random_urlsafe(32)
    await deps.create_transaction("linkedin", state, json.dumps({"nonce": nonce}))
    params = urllib.parse.urlencode({
        "response_type": "code", "client_id": deps.linkedin_client_id(),
        "redirect_uri": deps.linkedin_redirect_uri(), "state": state,
        "scope": "openid profile email", "nonce": nonce,
    })
    deps.logger.info(
        "LinkedIn authorization request prepared nonce_parameter_sent=%s scopes=%s",
        True, "openid profile email",
    )
    response = RedirectResponse(
        url=f"https://www.linkedin.com/oauth/v2/authorization?{params}", status_code=302
    )
    response.set_cookie(
        key=_cookie_name("linkedin"), value=state,
        max_age=deps.oauth_state_ttl_seconds(), httponly=True,
        secure=deps.oauth_cookie_secure(), samesite="lax",
        path="/api/auth/linkedin",
    )
    return response


async def linkedin_callback(
    code: str | None,
    state: str | None,
    error: str | None,
    error_description: str | None,
    linkedin_oauth_state: str | None,
    deps: OAuthRouteDependencies,
):
    deps.validate_linkedin_configuration()
    transaction_id, transaction_secret = await deps.consume_transaction(
        "linkedin", state, linkedin_oauth_state
    )
    if error:
        deps.logger.info(
            "LinkedIn authorization declined category=%s",
            "access_denied" if error == "access_denied" else "provider_error",
        )
        response = RedirectResponse(
            url=f"{deps.frontend_url()}/?auth_error=linkedin_cancelled", status_code=302
        )
        _delete_state_cookie(response, "linkedin", deps)
        return response
    if not code:
        raise HTTPException(status_code=400, detail="LinkedIn authorization code is missing.")
    try:
        nonce = json.loads(transaction_secret)["nonce"]
    except (TypeError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail="Invalid OAuth exchange.") from exc
    token_payload = await deps.exchange_linkedin_code(code)
    claims = await deps.validate_linkedin_id_token(token_payload["id_token"], nonce)
    candidate_id, needs_onboarding = await deps.find_or_create_linkedin_candidate(claims)
    profile = deps.linkedin_profile_from_claims(claims)
    candidate_token = deps.issue_candidate_session_token(candidate_id) if candidate_id else ""
    exchange_code = await deps.create_exchange(
        transaction_id,
        {"candidate_id": candidate_id, "candidate_token": candidate_token,
         "profile": profile, "needs_onboarding": needs_onboarding},
    )
    response = RedirectResponse(
        url=f"{deps.frontend_url()}/?exchange_code={urllib.parse.quote(exchange_code)}",
        status_code=302,
    )
    _delete_state_cookie(response, "linkedin", deps)
    return response


async def google_init(redirect: bool, deps: OAuthRouteDependencies):
    if not deps.google_client_id():
        raise HTTPException(status_code=503, detail="Google OAuth is not configured.")
    state = deps.random_urlsafe(32)
    code_verifier = deps.random_urlsafe(64)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode()).digest()
    ).rstrip(b"=").decode()
    await deps.create_transaction("google", state, code_verifier)
    params = urllib.parse.urlencode({
        "response_type": "code", "client_id": deps.google_client_id(),
        "redirect_uri": deps.google_redirect_uri(), "state": state,
        "scope": "openid profile email", "access_type": "online",
        "code_challenge": code_challenge, "code_challenge_method": "S256",
    })
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{params}"
    if redirect:
        response = RedirectResponse(url=auth_url, status_code=302)
        response.set_cookie(
            key=_cookie_name("google"), value=state,
            max_age=deps.oauth_state_ttl_seconds(), httponly=True,
            secure=deps.oauth_cookie_secure(), samesite="lax",
            path="/api/auth/google",
        )
        return response
    return _state_response("google", state, {"auth_url": auth_url, "state": state}, deps)


async def google_callback(
    code: str | None,
    state: str | None,
    google_oauth_state: str | None,
    deps: OAuthRouteDependencies,
    error: str | None = None,
    error_description: str | None = None,
):
    if not deps.google_client_id():
        raise HTTPException(status_code=503, detail="Google OAuth is not configured.")
    transaction_id, code_verifier = await deps.consume_transaction(
        "google", state, google_oauth_state
    )
    if error:
        deps.logger.info(
            "Google authorization declined category=%s",
            "access_denied" if error == "access_denied" else "provider_error",
        )
        response = RedirectResponse(
            url=f"{deps.frontend_url()}/?auth_error=google_cancelled", status_code=302
        )
        _delete_state_cookie(response, "google", deps)
        return response
    if not code:
        raise HTTPException(status_code=400, detail="Google authorization code is missing.")
    async with deps.http_client() as client:
        token_resp = await client.post(
            "https://oauth2.googleapis.com/token",
            data={"grant_type": "authorization_code", "code": code,
                  "redirect_uri": deps.google_redirect_uri(),
                  "client_id": deps.google_client_id(),
                  "client_secret": deps.google_client_secret(),
                  "code_verifier": code_verifier},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if token_resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Google token exchange failed.")
        try:
            token_payload = token_resp.json()
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail="Google token exchange failed.") from exc
        access_token = token_payload.get("access_token") if isinstance(token_payload, dict) else None
        if not isinstance(access_token, str) or not access_token:
            raise HTTPException(status_code=400, detail="Google token exchange failed.")
        userinfo_resp = await client.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if userinfo_resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Failed to fetch Google profile.")
        try:
            userinfo = userinfo_resp.json()
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail="Google identity response is invalid.") from exc
    profile = deps.google_profile_from_userinfo(userinfo)
    candidate_id, account_linking_required = await deps.resolve_google_identity(profile)
    registration_blocked = candidate_id is None and not account_linking_required and not profile.get("email")
    needs_onboarding = candidate_id is None and not account_linking_required and not registration_blocked
    test_email = os.environ.get("TEST_CANDIDATE_EMAIL", "").strip()
    if test_email and (profile.get("email") or "").strip().lower() == test_email.lower():
        needs_onboarding = True
    candidate_token = deps.issue_candidate_session_token(candidate_id) if candidate_id else ""
    google_registration_token = ""
    if needs_onboarding and profile.get("email"):
        google_registration_token = deps.issue_google_registration_token(profile["google_id"], profile["email"])
    exchange_code = await deps.create_exchange(
        transaction_id,
        {"candidate_id": candidate_id, "candidate_token": candidate_token,
         "profile": profile, "needs_onboarding": needs_onboarding,
         "google_registration_token": google_registration_token,
         "account_linking_required": account_linking_required,
         "google_registration_blocked": registration_blocked},
    )
    response = RedirectResponse(
        url=f"{deps.frontend_url()}/?exchange_code={urllib.parse.quote(exchange_code)}",
        status_code=302,
    )
    _delete_state_cookie(response, "google", deps)
    return response


def create_oauth_router(dependencies: OAuthRouteDependencies) -> APIRouter:
    router = APIRouter()

    @router.post("/auth/session/exchange")
    async def exchange_route(exchange_code: str = Form(...)):
        return await session_exchange(exchange_code, dependencies)

    @router.post("/auth/local-development")
    async def local_route(email: str = Form(...)):
        return await local_development_login(email, dependencies)

    @router.get("/auth/linkedin/login")
    async def linkedin_init_route():
        return await linkedin_init(dependencies)

    @router.get("/auth/linkedin/callback")
    async def linkedin_callback_route(
        code: str | None = None, state: str | None = None,
        error: str | None = None, error_description: str | None = None,
        linkedin_oauth_state: str | None = Cookie(default=None),
    ):
        return await linkedin_callback(code, state, error, error_description, linkedin_oauth_state, dependencies)

    @router.get("/auth/google/init")
    async def google_init_route(redirect: bool = True):
        return await google_init(redirect, dependencies)

    @router.get("/auth/google/callback")
    async def google_callback_route(
        code: str | None = None, state: str | None = None,
        error: str | None = None, error_description: str | None = None,
        google_oauth_state: str | None = Cookie(default=None),
    ):
        return await google_callback(
            code,
            state,
            google_oauth_state,
            dependencies,
            error,
            error_description,
        )

    return router

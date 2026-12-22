"""HTTP middleware implementations used by the application composition root."""

import asyncio
import json
import logging
import re
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.requests import Request as StarletteRequest

logger = logging.getLogger(__name__)
_verify_candidate_session_token = None
_get_bearer_token = None
_resume_rate_limited = None
_resume_processing_semaphore = None
_resume_processing_timeout_seconds = 180
# How long a resume replacement waits for a free processing slot before it
# is told to retry. Waiting in line is fairer than failing at once.
_resume_processing_queue_seconds = 30
_runtime_environment = None
_production_environments: set[str] = set()


def configure_dependencies(dependencies: dict[str, Any]) -> None:
    globals().update(dependencies)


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

        async def replay_body():
            return {"type": "http.request", "body": body, "more_body": False}

        request = StarletteRequest(request.scope, receive=replay_body)
    return await call_next(request)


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
        if _resume_rate_limited(_resume_client_key(request)):
            return JSONResponse(
                status_code=429,
                content={
                    "detail": (
                        "Too many resume-processing requests. Please try again later."
                    )
                },
            )
        # This route only stores the file and starts processing in the
        # background, so it never takes a processing slot: many people can
        # upload at the same moment.
        return await call_next(request)
    if not resume_route:
        return await call_next(request)
    try:
        await asyncio.wait_for(
            _resume_processing_semaphore.acquire(),
            timeout=_resume_processing_queue_seconds,
        )
    except TimeoutError:
        return JSONResponse(
            status_code=503,
            content={"detail": "Resume processing is busy. Please retry shortly."},
        )
    try:
        return await asyncio.wait_for(
            call_next(request), timeout=_resume_processing_timeout_seconds
        )
    except TimeoutError:
        return JSONResponse(
            status_code=504,
            content={"detail": "Resume processing timed out. Please retry."},
        )
    finally:
        _resume_processing_semaphore.release()


def _resume_client_key(request: StarletteRequest) -> str:
    """Whose upload this is, so each person has their own allowance.

    Behind the hosting proxy, and on a shared office network, many people
    share one address; counting by address made one person's uploads use up
    everyone's. The candidate id or the sign-up token names the person; the
    route still checks it, so a made-up id only fills its own allowance.
    """
    candidate = request.query_params.get("existing_id")
    if candidate:
        return f"candidate:{candidate}"
    registration = request.headers.get("x-google-registration") or request.cookies.get(
        "eve_google_registration"
    )
    if registration:
        return f"registration:{registration[-32:]}"
    return f"address:{request.client.host if request.client else 'unknown'}"


async def enforce_candidate_route_ownership(request: StarletteRequest, call_next):
    """Protect every /candidate/{id}/ resource, including newly added routes."""
    match = re.match(r"^/api/candidate/([0-9a-fA-F-]{36})(?:/|$)", request.url.path)
    view_route = request.url.path.endswith("/view")
    if match and not view_route:
        try:
            token = _get_bearer_token(request.headers.get("authorization"))
            if not token:
                token = request.cookies.get("eve_candidate_session", "")
            _verify_candidate_session_token(token, match.group(1))
        except HTTPException as exc:
            return JSONResponse(
                status_code=exc.status_code, content={"detail": exc.detail}
            )
    return await call_next(request)


async def attach_candidate_session_header(request: StarletteRequest, call_next):
    """Make the HttpOnly session cookie available to existing auth dependencies."""
    has_authorization = any(
        key.lower() == b"authorization"
        for key, _value in request.scope.get("headers", [])
    )
    if not has_authorization:
        token = request.cookies.get("eve_candidate_session")
        if token:
            request.scope["headers"] = list(request.scope.get("headers", [])) + [
                (b"authorization", f"Bearer {token}".encode("ascii"))
            ]
    return await call_next(request)


async def add_security_headers(request: StarletteRequest, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if _runtime_environment() in _production_environments:
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response

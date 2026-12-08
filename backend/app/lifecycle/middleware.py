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
            return JSONResponse(status_code=400, content={"detail": "Transcript is empty."})

        async def replay_body():
            return {"type": "http.request", "body": body, "more_body": False}

        request = StarletteRequest(request.scope, receive=replay_body)
    return await call_next(request)


async def protect_resume_processing(request: StarletteRequest, call_next):
    resume_route = request.method == "POST" and (
        request.url.path == "/api/onboarding/parse-resume"
        or bool(re.match(r"^/api/candidate/[0-9a-fA-F-]{36}/resume/replace$", request.url.path))
    )
    if resume_route and request.url.path == "/api/onboarding/parse-resume":
        client_key = request.client.host if request.client else "unknown"
        if _resume_rate_limited(client_key):
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many resume-processing requests. Please try again later."},
            )
    if not resume_route:
        return await call_next(request)
    try:
        await asyncio.wait_for(_resume_processing_semaphore.acquire(), timeout=1)
    except TimeoutError:
        return JSONResponse(status_code=503, content={"detail": "Resume processing is busy. Please retry shortly."})
    try:
        return await asyncio.wait_for(call_next(request), timeout=_resume_processing_timeout_seconds)
    except TimeoutError:
        return JSONResponse(status_code=504, content={"detail": "Resume processing timed out. Please retry."})
    finally:
        _resume_processing_semaphore.release()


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
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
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
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response

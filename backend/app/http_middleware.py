"""HTTP middleware implementations with explicit application dependencies."""

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.requests import Request


@dataclass(frozen=True)
class MiddlewareDependencies:
    rate_limited: Callable[[str], bool]
    semaphore: Callable[[], Any]
    timeout: Callable[[], float]
    bearer_token: Callable[[str | None], Any]
    verify_session: Callable[[Any, str], None]
    is_production: Callable[[], bool]


async def reject_empty_voice_transcript_early(request: Request, call_next, deps: MiddlewareDependencies):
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

        request = Request(request.scope, receive=replay_body)
    return await call_next(request)


async def protect_resume_processing(request: Request, call_next, deps: MiddlewareDependencies):
    resume_route = request.method == "POST" and (
        request.url.path == "/api/onboarding/parse-resume"
        or bool(re.match(r"^/api/candidate/[0-9a-fA-F-]{36}/resume/replace$", request.url.path))
    )
    if resume_route and request.url.path == "/api/onboarding/parse-resume":
        client_key = request.client.host if request.client else "unknown"
        if deps.rate_limited(client_key):
            return JSONResponse(status_code=429, content={"detail": "Too many resume-processing requests. Please try again later."})
    if not resume_route:
        return await call_next(request)
    try:
        await asyncio.wait_for(deps.semaphore().acquire(), timeout=1)
    except TimeoutError:
        return JSONResponse(status_code=503, content={"detail": "Resume processing is busy. Please retry shortly."})
    try:
        return await asyncio.wait_for(call_next(request), timeout=deps.timeout())
    except TimeoutError:
        return JSONResponse(status_code=504, content={"detail": "Resume processing timed out. Please retry."})
    finally:
        deps.semaphore().release()


async def enforce_candidate_route_ownership(request: Request, call_next, deps: MiddlewareDependencies):
    match = re.match(r"^/api/candidate/([0-9a-fA-F-]{36})(?:/|$)", request.url.path)
    if match and not request.url.path.endswith("/view"):
        try:
            deps.verify_session(deps.bearer_token(request.headers.get("authorization")), match.group(1))
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    return await call_next(request)


async def add_security_headers(request: Request, call_next, deps: MiddlewareDependencies):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if deps.is_production():
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response

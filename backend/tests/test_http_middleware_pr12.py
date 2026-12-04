import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from app import http_middleware as middleware


def request(path, method="GET", body=b"", headers=()):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": method, "path": path, "headers": list(headers), "query_string": b"", "client": ("test", 1), "server": ("test", 80), "scheme": "http"}, receive)


@pytest.fixture
def deps():
    semaphore = asyncio.Semaphore(1)
    return middleware.MiddlewareDependencies(lambda _: False, lambda: semaphore, lambda: 1, lambda value: value, lambda token, candidate: None, lambda: True)


async def next_response(request):
    return Response(status_code=204)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"", b"not-json", b'{"transcript":"  "}'])
async def test_invalid_voice_returns_400(deps, body):
    response = await middleware.reject_empty_voice_transcript_early(request('/api/voice/candidate-intake', 'POST', body), next_response, deps)
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_valid_voice_replays_body(deps):
    body = b'{"transcript":"hello"}'
    async def consume(req):
        assert await req.body() == body
        return Response(status_code=204)
    assert (await middleware.reject_empty_voice_transcript_early(request('/api/voice/candidate-intake', 'POST', body), consume, deps)).status_code == 204


@pytest.mark.asyncio
async def test_resume_rate_limit_and_release(deps):
    limited = middleware.MiddlewareDependencies(lambda _: True, deps.semaphore, deps.timeout, deps.bearer_token, deps.verify_session, deps.is_production)
    assert (await middleware.protect_resume_processing(request('/api/onboarding/parse-resume', 'POST'), next_response, limited)).status_code == 429
    assert (await middleware.protect_resume_processing(request('/api/onboarding/parse-resume', 'POST'), next_response, deps)).status_code == 204
    assert deps.semaphore()._value == 1


@pytest.mark.asyncio
async def test_ownership_rejection_and_view_exception(deps):
    def reject(token, candidate):
        raise HTTPException(status_code=403, detail='denied')
    blocked = middleware.MiddlewareDependencies(deps.rate_limited, deps.semaphore, deps.timeout, deps.bearer_token, reject, deps.is_production)
    path = '/api/candidate/12345678-1234-1234-1234-123456789012/profile'
    assert (await middleware.enforce_candidate_route_ownership(request(path), next_response, blocked)).status_code == 403
    assert (await middleware.enforce_candidate_route_ownership(request(path + '/view'), next_response, blocked)).status_code == 204


@pytest.mark.asyncio
async def test_security_headers(deps):
    response = await middleware.add_security_headers(request('/'), next_response, deps)
    assert response.headers['x-frame-options'] == 'DENY'
    assert response.headers['x-content-type-options'] == 'nosniff'
    assert response.headers['referrer-policy'] == 'same-origin'
    assert response.headers['strict-transport-security'] == 'max-age=31536000; includeSubDomains'


@pytest.mark.asyncio
async def test_resume_timeout_releases_capacity(deps):
    entered = asyncio.Event()

    async def blocked(_request):
        entered.set()
        await asyncio.Event().wait()

    response = await middleware.protect_resume_processing(
        request('/api/onboarding/parse-resume', 'POST'), blocked, replace(deps, timeout=lambda: 0.01)
    )
    assert entered.is_set()
    assert response.status_code == 504
    assert json.loads(response.body) == {'detail': 'Resume processing timed out. Please retry.'}
    assert deps.semaphore()._value == 1


@pytest.mark.asyncio
async def test_resume_saturation_returns_503_without_releasing_unowned_permit(deps):
    semaphore = deps.semaphore()
    await semaphore.acquire()
    response = await middleware.protect_resume_processing(
        request('/api/onboarding/parse-resume', 'POST'), next_response, deps
    )
    assert response.status_code == 503
    assert json.loads(response.body) == {'detail': 'Resume processing is busy. Please retry shortly.'}
    assert semaphore._value == 0
    semaphore.release()


@pytest.mark.asyncio
async def test_resume_cancellation_releases_capacity(deps):
    entered = asyncio.Event()

    async def blocked(_request):
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(middleware.protect_resume_processing(
        request('/api/onboarding/parse-resume', 'POST'), blocked, deps
    ))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert deps.semaphore()._value == 1


@pytest.mark.asyncio
async def test_resume_downstream_exception_releases_capacity(deps):
    async def fail(_request):
        raise ValueError('downstream')

    with pytest.raises(ValueError, match='downstream'):
        await middleware.protect_resume_processing(
            request('/api/onboarding/parse-resume', 'POST'), fail, deps
        )
    assert deps.semaphore()._value == 1


@pytest.mark.asyncio
async def test_missing_ownership_token_is_passed_to_verifier(deps):
    calls = []

    def verify(token, candidate):
        calls.append((token, candidate))
        raise HTTPException(status_code=401, detail='missing token')

    path = '/api/candidate/12345678-1234-1234-1234-123456789012/profile'
    response = await middleware.enforce_candidate_route_ownership(
        request(path), next_response, replace(deps, verify_session=verify)
    )
    assert response.status_code == 401
    assert json.loads(response.body) == {'detail': 'missing token'}
    assert calls == [(None, '12345678-1234-1234-1234-123456789012')]


@pytest.mark.asyncio
async def test_server_registration_and_request_time_dependency_lookup(monkeypatch):
    import server

    registrations = [
        (entry.cls.__name__, getattr(entry.kwargs.get("dispatch"), "__name__", None))
        for entry in server.app.user_middleware
    ]
    assert registrations == [
        ("CORSMiddleware", None),
        ("BaseHTTPMiddleware", "add_security_headers"),
        ("BaseHTTPMiddleware", "enforce_candidate_route_ownership"),
        ("BaseHTTPMiddleware", "protect_resume_processing"),
        ("BaseHTTPMiddleware", "reject_empty_voice_transcript_early"),
    ]
    calls = []
    monkeypatch.setattr(server, "_resume_rate_limited", lambda client: calls.append(client) or True)
    response = await server.protect_resume_processing(
        request('/api/onboarding/parse-resume', 'POST'), next_response
    )
    assert response.status_code == 429
    assert calls == ["test"]

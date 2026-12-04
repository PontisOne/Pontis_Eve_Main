from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api import candidate_routes as routes


def _dependencies(authorize=None, get_row=None):
    authorize = authorize or (lambda *_: None)
    get_row = get_row or (lambda _candidate_id: _async({"id": "candidate-1", "raw_data": {}}))
    return routes.CandidateRouteDependencies(
        profile=SimpleNamespace(),
        profile_read=SimpleNamespace(
            get_profile_payload=AsyncMock(return_value={"name": "Candidate"}),
            parse_raw_data=lambda value: value if isinstance(value, dict) else {},
        ),
        profile_update=SimpleNamespace(),
        onboarding=SimpleNamespace(),
        account=SimpleNamespace(),
        get_candidate_row=get_row,
        authorize_candidate=authorize,
        verify_candidate_session=lambda *_: None,
        get_bearer_token=lambda _authorization: "token",
        read_upload_limited=AsyncMock(return_value=b"image"),
        max_photo_bytes=1024,
        pdf_safe_text=lambda value: str(value or ""),
        pdf_filename=lambda name, candidate_id: f"{name}-{candidate_id}.pdf",
        build_candidate_profile_pdf=lambda _profile: b"pdf",
    )


async def _async(value):
    return value


def test_router_registers_each_candidate_route_once():
    router = routes.create_candidate_router(_dependencies())
    registered = [
        (next(iter(route.methods)), route.path)
        for route in router.routes
    ]
    assert registered == [
        ("POST", "/candidate/{candidate_id}/photo"),
        ("GET", "/candidate/{candidate_id}/photo/view"),
        ("DELETE", "/candidate/{candidate_id}/photo"),
        ("DELETE", "/candidate/{candidate_id}/account"),
        ("GET", "/candidate/{candidate_id}/profile"),
        ("GET", "/candidate/{candidate_id}/profile/strength"),
        ("PUT", "/candidate/{candidate_id}/profile"),
        ("GET", "/candidate/{candidate_id}/profile/download"),
        ("POST", "/onboarding/parse-resume"),
    ]
    assert len(registered) == len(set(registered))


def test_photo_authorization_rejects_before_candidate_lookup_or_upload():
    events = []

    def reject(*_args):
        events.append("authorize")
        raise ValueError("unauthorized")

    async def lookup(_candidate_id):
        events.append("lookup")
        return {}

    deps = _dependencies(authorize=reject, get_row=lookup)
    with pytest.raises(ValueError, match="unauthorized"):
        asyncio.run(routes.upload_profile_photo("candidate-1", object(), deps=deps))
    assert events == ["authorize"]


def test_profile_authorization_rejects_before_profile_lookup():
    events = []

    def reject(*_args):
        events.append("authorize")
        raise ValueError("unauthorized")

    async def lookup(_candidate_id):
        events.append("lookup")
        return {}

    deps = _dependencies(authorize=reject, get_row=lookup)
    with pytest.raises(ValueError, match="unauthorized"):
        asyncio.run(routes.get_candidate_profile("candidate-1", deps=deps))
    assert events == ["authorize"]


def test_profile_handlers_delegate_to_candidate_profile_service(monkeypatch):
    profile = {"id": "candidate-2", "name": "Ada"}
    get_profile = AsyncMock(return_value=profile)
    update_profile = AsyncMock(return_value={"id": "candidate-2", "name": "Ada Updated"})
    strength = AsyncMock(return_value={"profile_strength": {"percent": 80}})
    monkeypatch.setattr(routes.candidate_profile_service, "get_profile", get_profile)
    monkeypatch.setattr(routes.candidate_profile_service, "update_profile", update_profile)
    monkeypatch.setattr(routes.candidate_profile_service, "get_profile_strength", strength)
    deps = _dependencies(get_row=lambda _id: _async(profile))
    body = routes.ManualProfileUpdateRequest(name="Ada Updated")

    assert asyncio.run(routes.get_candidate_profile("candidate-2", deps=deps)) == profile
    assert asyncio.run(routes.update_candidate_profile("candidate-2", body, deps=deps))["name"] == "Ada Updated"
    assert asyncio.run(routes.get_candidate_profile_strength("candidate-2", deps=deps))["profile_strength"]["percent"] == 80
    get_profile.assert_awaited_once_with("candidate-2", deps.profile_read)
    update_profile.assert_awaited_once_with("candidate-2", body, deps.profile_update)
    strength.assert_awaited_once_with("candidate-2", deps.profile_read)


def test_profile_download_uses_injected_extracted_pdf_owner(monkeypatch):
    deps = _dependencies()
    deps.profile_read.get_profile_payload = AsyncMock(return_value={"name": "Ada"})
    builder = lambda profile: b"extracted-pdf:" + profile["name"].encode()
    deps = routes.CandidateRouteDependencies(
        **{**deps.__dict__, "build_candidate_profile_pdf": builder}
    )

    response = asyncio.run(routes.download_candidate_profile("candidate-2", deps=deps))

    assert response.body == b"extracted-pdf:Ada"
    assert response.media_type == "application/pdf"


def test_resume_route_uses_injected_onboarding_service(monkeypatch):
    deps = _dependencies()
    onboard = AsyncMock(return_value={"candidate_id": "candidate-2"})
    monkeypatch.setattr(routes.candidate_onboarding_service, "onboard_resume", onboard)
    upload = object()

    result = asyncio.run(routes.parse_resume(upload, "candidate-2", "Bearer token", deps=deps))

    assert result == {"candidate_id": "candidate-2"}
    args = onboard.await_args.args
    assert args[:3] == (upload, "candidate-2", "Bearer token")
    assert args[4] is deps.onboarding

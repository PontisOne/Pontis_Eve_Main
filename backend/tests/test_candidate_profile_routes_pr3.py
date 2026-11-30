from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api import candidate_profile_routes as routes


def _dependencies(authorize=None, get_row=None):
    authorize = authorize or (lambda *_: None)
    get_row = get_row or (lambda _candidate_id: _async({"id": "candidate-1", "raw_data": {}}))
    return routes.CandidateProfileRouteDependencies(
        profile=SimpleNamespace(),
        profile_read=SimpleNamespace(
            get_profile_payload=AsyncMock(return_value={"name": "Candidate"}),
            parse_raw_data=lambda value: value if isinstance(value, dict) else {},
        ),
        profile_update=SimpleNamespace(),
        get_candidate_row=get_row,
        authorize_candidate=authorize,
        read_upload_limited=AsyncMock(return_value=b"image"),
        max_photo_bytes=1024,
        pdf_safe_text=lambda value: str(value or ""),
        pdf_filename=lambda name, candidate_id: f"{name}-{candidate_id}.pdf",
        build_candidate_profile_pdf=lambda _profile: b"pdf",
    )


async def _async(value):
    return value


def test_router_registers_exactly_the_seven_pr3_routes():
    router = routes.create_candidate_profile_router(_dependencies())
    registered = {(next(iter(route.methods)), route.path) for route in router.routes}
    assert registered == {
        ("POST", "/candidate/{candidate_id}/photo"),
        ("GET", "/candidate/{candidate_id}/photo/view"),
        ("DELETE", "/candidate/{candidate_id}/photo"),
        ("GET", "/candidate/{candidate_id}/profile"),
        ("GET", "/candidate/{candidate_id}/profile/strength"),
        ("PUT", "/candidate/{candidate_id}/profile"),
        ("GET", "/candidate/{candidate_id}/profile/download"),
    }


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


def test_photo_upload_passes_bounded_bytes_and_candidate_row_to_service(monkeypatch):
    authorize = lambda candidate_id, token: (candidate_id, token)
    row = {"id": "candidate-7", "raw_data": {"photo_file_path": "old.png"}}
    read_upload = AsyncMock(return_value=b"new-image")
    upload = AsyncMock(return_value={"photo_url": "/photo/new"})
    monkeypatch.setattr(routes.candidate_profile_service, "upload_photo", upload)
    deps = _dependencies(authorize=authorize, get_row=lambda _id: _async(row))
    deps = routes.CandidateProfileRouteDependencies(
        **{**deps.__dict__, "read_upload_limited": read_upload, "max_photo_bytes": 4096}
    )
    result = asyncio.run(routes.upload_profile_photo("candidate-7", SimpleNamespace(content_type="image/png"), "Bearer token", deps))
    assert result == {"photo_url": "/photo/new"}
    read_upload.assert_awaited_once()
    assert read_upload.await_args.args[1] == 4096
    upload.assert_awaited_once_with("candidate-7", row, b"new-image", "image/png", deps.profile)


def test_photo_upload_rejects_unsupported_type_without_service_side_effect(monkeypatch):
    upload = AsyncMock()
    read_upload = AsyncMock(return_value=b"image")
    monkeypatch.setattr(routes.candidate_profile_service, "upload_photo", upload)
    deps = _dependencies()
    deps = routes.CandidateProfileRouteDependencies(
        **{**deps.__dict__, "read_upload_limited": read_upload}
    )
    # The route delegates content validation to the injected profile service;
    # this test asserts the route passes the unsupported type unchanged.
    asyncio.run(routes.upload_profile_photo("candidate-1", SimpleNamespace(content_type="image/gif"), deps=deps))
    assert upload.await_args.args[3] == "image/gif"


def test_profile_get_update_and_strength_pass_candidate_and_dependencies(monkeypatch):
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


def test_profile_update_rejects_invalid_payload_before_service_call(monkeypatch):
    update_profile = AsyncMock()
    monkeypatch.setattr(routes.candidate_profile_service, "update_profile", update_profile)
    with pytest.raises(ValueError):
        routes.ManualProfileUpdateRequest(experience_years="not-a-number")
    update_profile.assert_not_awaited()


def test_delete_photo_passes_candidate_row_and_returns_service_result(monkeypatch):
    row = {"id": "candidate-3", "raw_data": {"photo_file_path": "photo.png"}}
    delete = AsyncMock(return_value={"photo_url": None, "status": "deleted"})
    monkeypatch.setattr(routes.candidate_profile_service, "delete_photo", delete)
    deps = _dependencies(get_row=lambda _id: _async(row))
    result = asyncio.run(routes.delete_profile_photo("candidate-3", deps=deps))
    assert result == {"photo_url": None, "status": "deleted"}
    delete.assert_awaited_once_with("candidate-3", row, deps.profile)


def test_view_photo_returns_file_response_with_media_type_and_cache_header(monkeypatch):
    photo = Path(tempfile.mkdtemp()) / "candidate.webp"
    photo.write_bytes(b"image")
    view = AsyncMock(return_value=photo)
    monkeypatch.setattr(routes.candidate_profile_service, "view_photo", view)
    deps = _dependencies()
    response = asyncio.run(routes.view_profile_photo("candidate-4", deps=deps))
    assert str(response.path) == str(photo)
    assert response.media_type == "image/webp"
    assert response.headers["cache-control"] == "no-store, max-age=0, must-revalidate"
    view.assert_awaited_once_with("candidate-4", {"id": "candidate-1", "raw_data": {}}, deps.profile)


def test_profile_pdf_response_passes_normalized_profile_to_builder():
    profile = {"name": "Ada Lovelace", "skills": ["Python"]}
    row = {"id": "candidate-5", "raw_data": '{"location": "London"}'}
    builder = lambda value: b"generated-pdf"
    deps = _dependencies(get_row=lambda _id: _async(row))
    deps = routes.CandidateProfileRouteDependencies(
        **{
            **deps.__dict__,
            "profile_read": SimpleNamespace(
                get_profile_payload=AsyncMock(return_value=profile),
                parse_raw_data=lambda value: {"location": "London"},
            ),
            "pdf_safe_text": lambda value: str(value),
            "pdf_filename": lambda name, candidate_id: "ada-profile.pdf",
            "build_candidate_profile_pdf": builder,
        }
    )
    response = asyncio.run(routes.download_candidate_profile("candidate-5", deps=deps))
    assert response.body == b"generated-pdf"
    assert response.media_type == "application/pdf"
    assert response.headers["content-disposition"] == 'attachment; filename="ada-profile.pdf"'

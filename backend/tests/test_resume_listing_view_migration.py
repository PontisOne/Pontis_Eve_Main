from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://user:password@127.0.0.1:5432/testdb",
)
os.environ.setdefault("GROQ_API_KEY", "construction-test-key")
os.environ.setdefault(
    "EVE_DOCS_DIR",
    str(Path(__file__).resolve().parents[1] / ".resume-list-view-test-docs"),
)

import server  # noqa: E402


@pytest.mark.asyncio
async def test_server_document_listing_delegates_to_extracted_router(monkeypatch):
    deps = object()
    calls = []

    async def delegated(candidate_id, authorization, *, deps):
        calls.append((candidate_id, authorization, deps))
        return {"resume": None, "certificates": [], "application_resumes": []}

    monkeypatch.setattr(server, "_build_resume_route_dependencies", lambda: deps)
    monkeypatch.setattr(server._resume_routes, "get_candidate_documents", delegated)

    result = await server.get_candidate_documents("candidate-1", "Bearer token")

    assert result == {"resume": None, "certificates": [], "application_resumes": []}
    assert calls == [("candidate-1", "Bearer token", deps)]


@pytest.mark.asyncio
async def test_server_resume_view_delegates_with_all_compatibility_arguments(monkeypatch):
    deps = object()
    calls = []

    async def delegated(
        candidate_id,
        download,
        authorization,
        candidate_token,
        *,
        deps,
    ):
        calls.append(
            (candidate_id, download, authorization, candidate_token, deps)
        )
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(server, "_build_resume_route_dependencies", lambda: deps)
    monkeypatch.setattr(server._resume_routes, "view_resume", delegated)

    response = await server.view_resume(
        "candidate-1",
        download=True,
        authorization="Bearer token",
        candidate_token="form-token",
    )

    assert response.status_code == 200
    assert calls == [
        ("candidate-1", True, "Bearer token", "form-token", deps)
    ]


@pytest.mark.asyncio
async def test_extracted_listing_preserves_authorization_before_lookup(monkeypatch):
    from app.api import resume_routes

    events = []

    async def get_candidate(_candidate_id):
        events.append("lookup")
        return {}

    def verify(_token, _candidate_id):
        events.append("authorize")
        raise server.HTTPException(status_code=401, detail="Unauthorized")

    deps = SimpleNamespace(
        verify_candidate_session=verify,
        get_bearer_token=lambda value: value,
        get_candidate_row=get_candidate,
        resume_management=object(),
    )

    with pytest.raises(server.HTTPException) as exc:
        await resume_routes.get_candidate_documents(
            "candidate-1", "token", deps=deps
        )

    assert exc.value.status_code == 401
    assert events == ["authorize"]


@pytest.mark.asyncio
async def test_extracted_resume_view_missing_document_is_preserved(monkeypatch):
    from app.api import resume_routes

    async def get_candidate(_candidate_id):
        return {"resume_file_path": "missing.pdf"}

    async def resolve(*_args, **_kwargs):
        raise server.HTTPException(status_code=404, detail="No resume found.")

    monkeypatch.setattr(
        "app.services.resume_management_service.resolve_resume_document", resolve
    )
    deps = SimpleNamespace(
        verify_document_view_session=lambda *_args: None,
        get_candidate_row=get_candidate,
        resume_management=object(),
        document_media_type=lambda _path: "application/pdf",
    )

    with pytest.raises(server.HTTPException) as exc:
        await resume_routes.view_resume("candidate-1", deps=deps)

    assert exc.value.status_code == 404

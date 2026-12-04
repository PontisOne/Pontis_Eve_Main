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
    str(Path(__file__).resolve().parents[1] / ".resume-delete-test-docs"),
)

import server  # noqa: E402
from app.services import resume_management_service  # noqa: E402


@pytest.mark.asyncio
async def test_server_delete_resume_delegates_dynamically(monkeypatch):
    dependencies = object()
    calls = []
    responses = [{"status": "deleted"}, {"status": "deleted-again"}]

    def build_dependencies():
        calls.append("factory")
        return dependencies

    async def delegated(candidate_id, authorization, *, deps):
        calls.append((candidate_id, authorization, deps))
        return responses.pop(0)

    monkeypatch.setattr(server, "_build_resume_route_dependencies", build_dependencies)
    monkeypatch.setattr(server._resume_routes, "delete_resume", delegated)

    first = await server.delete_resume("candidate-1", "Bearer first")
    second = await server.delete_resume("candidate-1", "Bearer second")

    assert first == {"status": "deleted"}
    assert second == {"status": "deleted-again"}
    assert calls == [
        "factory",
        ("candidate-1", "Bearer first", dependencies),
        "factory",
        ("candidate-1", "Bearer second", dependencies),
    ]


@pytest.mark.asyncio
async def test_server_delete_resume_propagates_extracted_handler_exception(monkeypatch):
    error = server.HTTPException(status_code=401, detail="Unauthorized")

    async def delegated(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(server._resume_routes, "delete_resume", delegated)
    monkeypatch.setattr(server, "_build_resume_route_dependencies", lambda: object())

    with pytest.raises(server.HTTPException) as raised:
        await server.delete_resume("candidate-1", "Bearer token")

    assert raised.value is error


class _FakeSession:
    def __init__(self, result):
        self.result = result
        self.executed = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, statement, parameters):
        self.executed.append((str(statement), parameters))
        return self.result

    async def commit(self):
        self.committed = True


@pytest.mark.asyncio
async def test_delete_candidate_resume_deletes_row_invalidates_cache_and_cleans_file(
    tmp_path,
):
    class Result:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    first = _FakeSession(Result(("resume-1", "resume.pdf")))
    second = _FakeSession(Result(None))
    sessions = iter((first, second))
    invalidated = []
    stored = tmp_path / "resume.pdf"
    stored.write_bytes(b"resume")

    class Cache:
        async def invalidate(self, candidate_id):
            invalidated.append(candidate_id)

    dependencies = resume_management_service.ResumeManagementDependencies(
        session_local=lambda: next(sessions),
        parse_raw_data=lambda value: {},
        resolve_document_path=lambda *_args: stored,
        candidate_storage_dir=lambda _candidate_id: tmp_path,
        document_media_type=lambda _path: "application/pdf",
        read_pdf_text=lambda _data: ("", False),
        parse_resume=None,
        upsert_candidate=None,
        load_candidate_certificates=None,
        normalize_frontend=None,
        get_candidate_row=None,
        profile_cache=lambda: Cache(),
        http_exception=server.HTTPException,
        is_candidate_resume_path=lambda *_args: True,
        backfill_skill_evidence=None,
        normalize_skills=None,
        pdf_filename=None,
        pdf_safe_text=None,
    )

    result = await resume_management_service.delete_candidate_resume(
        "candidate-1", dependencies
    )

    assert result == {"status": "deleted"}
    assert first.committed is False
    assert second.committed is True
    assert invalidated == ["candidate-1"]
    assert not stored.exists()
    assert "DELETE FROM internal_candidate_resumes" in second.executed[0][0]


@pytest.mark.asyncio
async def test_delete_candidate_resume_preserves_missing_resume_404():
    class Result:
        def fetchone(self):
            return None

    session = _FakeSession(Result())
    dependencies = SimpleNamespace(
        session_local=lambda: session,
        http_exception=server.HTTPException,
    )

    with pytest.raises(server.HTTPException) as raised:
        await resume_management_service.delete_candidate_resume(
            "candidate-1", dependencies
        )

    assert raised.value.status_code == 404
    assert raised.value.detail == "No resume found."

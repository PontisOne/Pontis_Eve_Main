"""Characterization tests for the current provider ownership contract."""

import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


def _completion(content: str = '{"name": "Jane Doe"}') -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def _client(create) -> SimpleNamespace:
    return SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=create),
        )
    )


def test_server_exposes_shared_sarvam_singleton():
    import importlib

    import app.providers.registry as registry
    import server
    from sarvam_client import SarvamClient

    first = server.openai_client
    second = importlib.import_module("server").openai_client

    assert isinstance(server.openai_client, SarvamClient)
    assert first is second
    assert server.openai_client is registry.openai_client
    assert server.SARVAM_MODEL == registry.SARVAM_MODEL


@pytest.mark.asyncio
async def test_patching_server_client_affects_resume_parser(monkeypatch):
    import server

    create = AsyncMock(return_value=_completion())
    monkeypatch.setattr(server, "openai_client", _client(create))

    parsed = await server._parse_resume_with_llm("Jane Doe\nPython developer")

    assert parsed["name"] == "Jane Doe"
    create.assert_awaited_once()


@pytest.mark.asyncio
async def test_patching_server_model_affects_resume_parser(monkeypatch):
    import server

    create = AsyncMock(return_value=_completion())
    monkeypatch.setattr(server, "openai_client", _client(create))
    monkeypatch.setattr(server, "SARVAM_MODEL", "characterization-model")

    await server._parse_resume_with_llm("Jane Doe\nPython developer")

    assert create.await_args.kwargs["model"] == "characterization-model"


def test_profile_service_resolves_server_provider_lazily(monkeypatch):
    import profile_extraction_service
    import server

    fake_client = object()
    monkeypatch.setattr(server, "openai_client", fake_client)
    monkeypatch.setattr(server, "SARVAM_MODEL", "lazy-characterization-model")

    client, model = profile_extraction_service._client_and_model()

    assert client is fake_client
    assert model == "lazy-characterization-model"


def test_profile_service_preserves_explicit_injection():
    import profile_extraction_service

    fake_client = object()

    client, model = profile_extraction_service._client_and_model(
        client=fake_client,
        model="injected-model",
    )

    assert client is fake_client
    assert model == "injected-model"


@pytest.mark.asyncio
async def test_job_skill_extraction_constructs_fresh_sarvam_client_per_call(
    monkeypatch,
):
    import sarvam_client
    from app.job_ingestion.job_skill_extraction import extract_missing_job_skills

    instances = []

    class FakeSarvamClient:
        def __init__(self):
            instances.append(self)
            self.create = AsyncMock(
                return_value=_completion(json.dumps({"skills": ["Python"]}))
            )
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self.create),
            )

    monkeypatch.setattr(sarvam_client, "SarvamClient", FakeSarvamClient)

    def job(job_id: str) -> dict:
        return {
            "ats_job_id": job_id,
            "title": "Engineer",
            "description": "Build APIs",
            "requirements": "",
            "responsibilities": "",
            "skills": [],
            "skills_required": [],
            "structured_data": {},
        }

    await extract_missing_job_skills(job("characterization-1"))
    await extract_missing_job_skills(job("characterization-2"))

    assert len(instances) == 2
    assert instances[0] is not instances[1]
    assert instances[0].create.await_count == 1
    assert instances[1].create.await_count == 1


def test_sarvam_client_module_does_not_import_server():
    result = subprocess.run(
        [sys.executable, "-c", "import sys; import sarvam_client; assert 'server' not in sys.modules"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_resume_parser_uses_the_configured_sarvam_client(monkeypatch):
    import server

    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                message=SimpleNamespace(
                                    content='{"name": "Candidate", "skills": []}'
                                )
                            )
                        ]
                    )
                )
            )
        )
    )
    monkeypatch.setattr(server, "openai_client", client)
    monkeypatch.setattr(server, "SARVAM_MODEL", "sarvam-test-model")

    parsed = await server._parse_resume_with_llm("Candidate\nResume text")

    assert parsed["name"] == "Candidate"
    client.chat.completions.create.assert_awaited_once()
    assert client.chat.completions.create.await_args.kwargs["model"] == (
        "sarvam-test-model"
    )

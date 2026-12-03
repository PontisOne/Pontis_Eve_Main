import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402
from app.api import chat_routes  # noqa: E402
from app.services import chat_service  # noqa: E402
from app.services import chat_profile_service  # noqa: E402


def test_chat_routes_are_owned_by_extracted_router():
    routes = {
        (method, route.path, route.endpoint.__module__)
        for route in server.app.routes
        if route.path in {"/api/chat", "/api/candidate/{candidate_id}/chat"}
        for method in route.methods or ()
    }
    assert routes == {
        ("POST", "/api/chat", "app.api.chat_routes"),
        ("GET", "/api/candidate/{candidate_id}/chat", "app.api.chat_routes"),
    }


@pytest.mark.asyncio
async def test_chat_service_invokes_injected_handler():
    calls = []

    async def handler(request, authorization):
        calls.append((request, authorization))
        return "handled"

    result = await chat_service.handle_chat(
        "request", "Bearer token", chat_service.ChatDependencies(handler=handler)
    )
    assert result == "handled"
    assert calls == [("request", "Bearer token")]


def test_extracted_chat_modules_do_not_import_server():
    root = Path(__file__).resolve().parents[1]
    for path in (
        root / "app" / "api" / "chat_routes.py",
        root / "app" / "services" / "chat_service.py",
        root / "app" / "services" / "chat_repository.py",
        root / "app" / "services" / "chat_schemas.py",
    ):
        assert "import server" not in path.read_text(encoding="utf-8")
        assert "from server" not in path.read_text(encoding="utf-8")


def test_profile_extraction_adapters_preserve_chat_persistence_shapes():
    class Result:
        status = "ok"
        target_field = "education"
        value = [{"degree": "BSc", "institution": "Example U", "graduation_year": 2020}]

    assert chat_profile_service.education_extraction_updates(
        Result(), lambda value: str(value or "").strip()
    ) == {
        "education": [
            {"degree": "BSc", "institution": "Example U", "end_date": "2020"}
        ]
    }

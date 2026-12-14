"""The onboarding mobile number must be the identity the resume is checked against.

Flow under test: step 1 saves the typed number via PUT /candidate/{id}/phone,
then the background resume parser compares the resume's phone with it and
fails processing on a mismatch instead of adopting the resume's number.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.profile import router as profile_router
from app.resumes.service import (
    RESUME_PHONE_MISMATCH_ERROR,
    run_resume_parse_in_background,
)
from fastapi import HTTPException
from pydantic import ValidationError

CANDIDATE_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _restore_profile_router_dependencies():
    original = profile_router._dependencies
    yield
    profile_router._dependencies = original


class FakeDb:
    """Minimal async session: records SQL and answers the identity lookup."""

    def __init__(self, store: dict, rowcount: int = 1):
        self.store = store
        self.rowcount = rowcount

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, statement, params=None):
        sql = str(statement)
        params = params or {}
        self.store.setdefault("sql", []).append((sql, params))
        result = MagicMock()
        if sql.startswith("SELECT email, phone FROM candidates"):
            result.fetchone.return_value = (
                self.store.get("email", ""),
                self.store.get("phone", ""),
            )
        elif sql.startswith("UPDATE candidates SET phone"):
            if self.rowcount:
                self.store["phone"] = params["phone"]
            result.rowcount = self.rowcount
        elif "parsing_status = 'failed'" in sql:
            self.store["parsing_status"] = "failed"
            self.store["last_error"] = params["error"]
        return result

    async def commit(self):
        self.store["commits"] = self.store.get("commits", 0) + 1


def _configure_profile_router(store: dict, rowcount: int = 1):
    cache = SimpleNamespace(invalidate=AsyncMock())
    persistence = SimpleNamespace(
        session_local=lambda: FakeDb(store, rowcount),
        profile_cache=cache,
        http_exception=HTTPException,
    )
    deps = SimpleNamespace(persistence=persistence, authorize_candidate=MagicMock())
    profile_router.configure_dependencies(deps)
    return deps


async def _run_background_parse(store: dict, resume_phone: str):
    upsert = AsyncMock()
    deps = SimpleNamespace(
        session_local=lambda: FakeDb(store),
        extract_resume_text=lambda _bytes, _ext: ("resume text " * 20, False),
        upsert_candidate=upsert,
        run_profile_ai=None,
        trigger_matching=AsyncMock(),
        seed_employment_gaps=None,
    )
    parse = AsyncMock(return_value={"name": "Asha", "email": "", "phone": resume_phone})
    await run_resume_parse_in_background(
        CANDIDATE_ID,
        b"%PDF-1.4 fake",
        "resume.pdf",
        dependencies=deps,
        active_candidates=set(),
        parse_resume=parse,
    )
    return upsert


@pytest.mark.asyncio
async def test_phone_endpoint_saves_entered_number_and_invalidates_cache():
    store: dict = {}
    deps = _configure_profile_router(store)

    response = await profile_router.update_candidate_phone(
        CANDIDATE_ID,
        profile_router.CandidatePhoneRequest(phone="+919876543210"),
        authorization="Bearer token",
    )

    assert response["phone"] == "+919876543210"
    assert store["phone"] == "+919876543210"
    deps.authorize_candidate.assert_called_once_with(CANDIDATE_ID, "Bearer token")
    deps.persistence.profile_cache.invalidate.assert_awaited_once_with(CANDIDATE_ID)


@pytest.mark.asyncio
async def test_phone_endpoint_returns_404_for_unknown_candidate():
    store: dict = {}
    _configure_profile_router(store, rowcount=0)

    with pytest.raises(HTTPException) as exc_info:
        await profile_router.update_candidate_phone(
            CANDIDATE_ID,
            profile_router.CandidatePhoneRequest(phone="+919876543210"),
            authorization="Bearer token",
        )

    assert exc_info.value.status_code == 404
    assert "commits" not in store


@pytest.mark.parametrize(
    "bad", ["9876543210", "+0123456789", "+91 98765 43210", "+12", ""]
)
def test_phone_request_requires_e164(bad):
    with pytest.raises(ValidationError):
        profile_router.CandidatePhoneRequest(phone=bad)


@pytest.mark.asyncio
async def test_resume_with_different_phone_than_entered_number_fails_processing():
    store: dict = {}
    _configure_profile_router(store)
    await profile_router.update_candidate_phone(
        CANDIDATE_ID,
        profile_router.CandidatePhoneRequest(phone="+919999900000"),
        authorization="t",
    )

    upsert = await _run_background_parse(store, resume_phone="+91 98765 43210")

    assert store["parsing_status"] == "failed"
    assert store["last_error"] == RESUME_PHONE_MISMATCH_ERROR
    upsert.assert_not_awaited()
    # The resume's number must not replace the number the candidate entered.
    assert store["phone"] == "+919999900000"


@pytest.mark.asyncio
async def test_resume_with_same_phone_in_another_format_is_accepted():
    store: dict = {}
    _configure_profile_router(store)
    await profile_router.update_candidate_phone(
        CANDIDATE_ID,
        profile_router.CandidatePhoneRequest(phone="+919876543210"),
        authorization="t",
    )

    upsert = await _run_background_parse(store, resume_phone="098765 43210")

    assert "parsing_status" not in store
    upsert.assert_awaited_once()


@pytest.mark.asyncio
async def test_resume_without_phone_is_accepted():
    store: dict = {"phone": "+919876543210"}

    upsert = await _run_background_parse(store, resume_phone="")

    assert "parsing_status" not in store
    upsert.assert_awaited_once()

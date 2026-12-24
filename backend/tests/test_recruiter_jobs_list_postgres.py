"""Opt-in PostgreSQL tests for the recruiter portal's paged list of all jobs."""

import asyncio
import os
import re
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from app.recruiter import router
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


def _safe_test_url(value: str | None) -> bool:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1" or not value:
        return False
    url = make_url(value)
    return (url.host or "") in {"localhost", "127.0.0.1", "::1"} and re.fullmatch(
        r"pontis_[a-z0-9_]*test[a-z0-9_]*", url.database or ""
    ) is not None


if not _safe_test_url(TEST_DATABASE_URL):
    pytest.skip(
        "Requires RUN_POSTGRES_INTEGRATION=1 and a local pontis_*test* database",
        allow_module_level=True,
    )

AGENCY = str(uuid.uuid4())
SECRET = "x" * 32


def _token() -> str:
    return jwt.encode(
        {
            "role": "recruiter",
            "email": router.AUTHORIZED_EMAIL,
            "exp": datetime.now(UTC) + timedelta(minutes=5),
        },
        SECRET,
        algorithm="HS256",
    )


async def _add(sessions, title, *, minutes=0, own=False, **overrides):
    values = {
        "id": str(uuid.uuid4()),
        "title": title,
        "url": f"https://ats.example/{title}",
        "active": True,
        "status": "active",
        "source": "recruiter_portal" if own else None,
        "agency": AGENCY if own else None,
        "minutes": minutes,
        **overrides,
    }
    async with sessions() as db:
        await db.execute(
            text("""
                INSERT INTO job_descriptions (id, title, description, job_url,
                    is_active, status, job_status, created_by_source, agency_id,
                    created_at)
                VALUES (CAST(:id AS uuid), :title, 'Long text', :url, :active, :status,
                    :status, :source, CAST(:agency AS uuid),
                    TIMESTAMP '2026-12-01 09:30:00.123456'
                    + :minutes * INTERVAL '1 minute')
            """),
            values,
        )
        await db.commit()
    return values["id"]


def _run(monkeypatch, column_type, scenario):
    async def run():
        schema = "recruiter_jobs_it_" + uuid.uuid4().hex
        admin = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
        engine = create_async_engine(
            TEST_DATABASE_URL,
            poolclass=NullPool,
            connect_args={"server_settings": {"search_path": schema}},
        )
        try:
            async with admin.begin() as conn:
                await conn.execute(text(f"CREATE SCHEMA {schema}"))
            async with engine.begin() as conn:
                await conn.execute(
                    text(f"""
                        CREATE TABLE job_descriptions (
                            id uuid PRIMARY KEY, title text, company_name text,
                            opportunity_type text, skills_required json,
                            experience_required text, salary_range text, location text,
                            remote_policy text, employment_type text, description text,
                            requirements text, job_url text, is_active boolean,
                            status text, job_status text, created_by_source text,
                            agency_id uuid, created_at {column_type},
                            updated_at {column_type})
                    """)
                )
            sessions = async_sessionmaker(engine)
            monkeypatch.setattr(router, "SessionLocal", sessions)
            monkeypatch.setenv("CANDIDATE_SESSION_SECRET", SECRET)
            monkeypatch.setenv("PONTIS_RECRUITER_AGENCY_ID", AGENCY)
            monkeypatch.setenv("FRONTEND_URL", "https://eve.example")
            await scenario(sessions)
        finally:
            await engine.dispose()
            async with admin.begin() as conn:
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
            await admin.dispose()

    asyncio.run(run())


async def _page(cursor=None):
    return await router.jobs(cursor=cursor, limit=10, eve_recruiter_session=_token())


@pytest.mark.parametrize("column_type", ["timestamptz", "timestamp"])
def test_pages_through_every_job_ten_at_a_time(monkeypatch, column_type):
    async def scenario(sessions):
        # Pairs share a timestamp, so the id has to break the tie.
        for index in range(22):
            await _add(sessions, f"imported-{index}", minutes=index // 2)
        await _add(sessions, "undated", minutes=None)
        await _add(sessions, "own", minutes=-999, own=True)

        first = await _page()
        # A sync adds newer jobs between two clicks on Show more.
        for index in range(12):
            await _add(sessions, f"synced-{index}", minutes=1000 + index)
        second = await _page(first["next_cursor"])
        third = await _page(second["next_cursor"])

        assert first["total"] == 24
        assert [len(p["jobs"]) for p in (first, second, third)] == [10, 10, 4]
        assert third["next_cursor"] is None
        titles = [job["title"] for p in (first, second, third) for job in p["jobs"]]
        assert titles[0] == "own"
        assert titles[-1] == "undated"
        assert set(titles) == {f"imported-{i}" for i in range(22)} | {"own", "undated"}

    _run(monkeypatch, column_type, scenario)


def test_imported_jobs_get_an_eve_link_and_keep_their_apply_url(monkeypatch):
    async def scenario(sessions):
        imported = await _add(sessions, "imported")
        own = await _add(
            sessions, "own-closed", own=True, active=False, status="closed"
        )
        await _add(sessions, "imported-closed", active=False, status="closed")

        result = await _page()

        assert result["total"] == 2
        jobs = {str(job["id"]): job for job in result["jobs"]}
        assert set(jobs) == {imported, own}
        assert jobs[imported]["eve_url"] == f"https://eve.example/?job_id={imported}"
        assert jobs[imported]["job_url"] == "https://ats.example/imported"
        assert jobs[imported]["is_own"] is False
        assert jobs[imported]["description"] is None
        assert jobs[own]["is_own"] is True
        assert jobs[own]["description"] == "Long text"

    _run(monkeypatch, "timestamptz", scenario)


def test_own_jobs_that_still_hold_their_eve_link_are_listed_without_a_url(monkeypatch):
    async def scenario(sessions):
        real = await _add(sessions, "real", own=True)
        old_id = str(uuid.uuid4())
        old = f"https://old-eve.example/?job_id={old_id}"
        await _add(sessions, "old", own=True, id=old_id, url=old)

        jobs = {str(job["id"]): job for job in (await _page())["jobs"]}

        assert jobs[real]["job_url"] == "https://ats.example/real"
        assert jobs[old_id]["job_url"] is None

    _run(monkeypatch, "timestamptz", scenario)


@pytest.mark.parametrize("cursor", ["nonsense", "2|2026-12-01|x", "1|bad|bad"])
def test_a_broken_cursor_is_rejected(monkeypatch, cursor):
    monkeypatch.setenv("CANDIDATE_SESSION_SECRET", SECRET)
    with pytest.raises(HTTPException) as error:
        asyncio.run(_page(cursor))
    assert error.value.status_code == 400

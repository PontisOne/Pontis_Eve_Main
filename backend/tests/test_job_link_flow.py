"""A candidate who came through ``eve/?job_id=``: their job always shows, they
are asked once about other jobs, and Eve greets them about it after a yes."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.responses import Response

from app.auth import router as auth_router
from app.chat import eve_v3
from app.jobs import job_link
from app.jobs import router as jobs_router

JOB = "3f0ca5c6-e7ae-4d92-8be5-d0c734f21830"
OTHER_JOB = "11111111-e7ae-4d92-8be5-d0c734f21830"


def _candidate(**raw):
    context = {"source": "recruiter_link", "job_id": JOB, **raw.pop("context", {})}
    return {
        "id": "c",
        "name": "Priya Rao",
        "raw_data": {"linkedin_apply_context": context, **raw},
    }


class _Result:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.rowcount = 1

    def first(self):
        return self.rows[0] if self.rows else None

    fetchone = first

    def mappings(self):
        return self

    def fetchall(self):
        return self.rows

    def scalar(self):
        return None


def _db(answers=(), log=None):
    """A fake session: the first ``answers`` pair whose text is in the SQL wins."""

    class Db:
        async def execute(self, statement, params=None):
            sql = " ".join(str(statement).split())
            if log is not None:
                log.append((sql, params or {}))
            for needle, rows in answers:
                if needle in sql:
                    return _Result(rows)
            return _Result()

        async def commit(self):
            return None

        def begin(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    return Db


ROW = {
    "rec_id": "rec-1", "job_id": JOB, "match_score": 0, "recommendation_rank": 1,
    "match_reason": {"type": "explicit_application_context"}, "tracked_at": None,
    "applied_at": None, "viewed_at": None, "application_status": None,
    "title": "Data Analyst", "company_name": "Acme", "location": "Pune",
    "salary_range": None, "employment_type": None, "remote_policy": None,
    "experience_level": None, "experience_required": None, "created_at": None,
    "skills_required": [], "description": "", "requirements": "", "skills": [],
    "company_logo_url": None, "job_url": "https://jobs.example/1",
    "opportunity_type": "intern",
}  # fmt: skip


def _use_router(monkeypatch, candidate, db, *, roles_open=False):
    async def row(_candidate_id):
        return candidate

    async def strength(*_args):
        return 40

    async def invalidate(_candidate_id):
        return None

    candidate.setdefault("_prefs_row", {})
    monkeypatch.setattr(jobs_router, "_authorize_candidate", lambda *_args: None)
    monkeypatch.setattr(jobs_router, "_get_candidate_row", row)
    monkeypatch.setattr(jobs_router, "_effective_profile_strength_percent", strength)
    monkeypatch.setattr(jobs_router, "_roles_are_open", lambda _c: roles_open)
    monkeypatch.setattr(jobs_router, "SessionLocal", db)
    monkeypatch.setattr(jobs_router.profile_cache, "invalidate", invalidate)


# --- New jobs below the profile-strength gate ------------------------------


@pytest.mark.asyncio
async def test_linked_job_shows_below_the_strength_gate(monkeypatch):
    log = []
    _use_router(
        monkeypatch,
        _candidate(),
        _db([("SELECT jd.id FROM job_descriptions", [(JOB,)]),
             ("SELECT cjr.id AS rec_id", [ROW])], log),
    )  # fmt: skip
    response = Response()
    jobs = await jobs_router.get_candidate_jobs("c", response=response)
    assert [(job["job_id"], job["locked"]) for job in jobs] == [(JOB, False)]
    assert jobs[0]["job_url"] == "https://jobs.example/1"
    assert jobs[0]["match_score"] is None
    assert response.headers["X-Total-Matching-Jobs"] == "1"
    assert any("INSERT INTO candidate_job_recommendations" in sql for sql, _ in log)


@pytest.mark.asyncio
async def test_strength_gate_still_applies_without_a_job_link(monkeypatch):
    _use_router(monkeypatch, {"id": "c", "raw_data": {}}, _db())
    with pytest.raises(HTTPException) as error:
        await jobs_router.get_candidate_jobs("c")
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_closed_or_dismissed_linked_job_is_not_shown(monkeypatch):
    _use_router(monkeypatch, _candidate(), _db())
    assert await jobs_router.get_candidate_jobs("c") == []
    _use_router(
        monkeypatch,
        _candidate(context={"dismissed": True}),
        _db([("SELECT jd.id", [(JOB,)]), ("SELECT cjr.id AS rec_id", [ROW])]),
    )
    assert await jobs_router.get_candidate_jobs("c") == []


@pytest.mark.asyncio
async def test_linked_job_of_any_type_stays_in_tracked_jobs(monkeypatch):
    log = []
    db = _db([("tracked_at IS NOT NULL", [ROW])], log)
    _use_router(monkeypatch, _candidate(), db)
    jobs = await jobs_router.get_tracked_jobs("c")
    assert [job["job_id"] for job in jobs] == [JOB]
    sql, params = log[-1]
    assert "OR CAST(cjr.job_id AS text) = CAST(:linked_job_id AS text)" in sql
    assert params["linked_job_id"] == JOB


# --- Asked once ------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("candidate", "answers", "pending", "greeting_due"),
    [
        (_candidate(), [("SELECT 1 FROM job_descriptions", [(1,)])], True, False),
        # Applied, dismissed or closed: nothing to wait for.
        (_candidate(), [], False, False),
        (_candidate(context={"dismissed": True}),
         [("SELECT 1 FROM job_descriptions", [(1,)])], False, False),
        (_candidate(job_link_choices={JOB: "cancel"}), [], False, False),
        (_candidate(job_link_choices={JOB: "yes"}), [], False, True),
        (_candidate(job_link_choices={JOB: "yes"}), [("messages @>", [(1,)])],
         False, False),
        # An answer about an earlier link does not count for this one.
        (_candidate(job_link_choices={OTHER_JOB: "yes"}),
         [("SELECT 1 FROM job_descriptions", [(1,)])], True, False),
        ({"id": "c", "raw_data": {}}, [], False, False),
    ],
)  # fmt: skip
async def test_state(monkeypatch, candidate, answers, pending, greeting_due):
    _use_router(monkeypatch, dict(candidate), _db(answers))
    state = await jobs_router.get_job_link("c")
    assert (state["pending"], state["greeting_due"]) == (pending, greeting_due)


@pytest.mark.asyncio
async def test_choice_is_saved_for_the_linked_job_only(monkeypatch):
    log = []
    _use_router(monkeypatch, _candidate(), _db(log=log))
    body = jobs_router.JobLinkChoiceRequest(job_id=JOB, choice="yes")
    assert (await jobs_router.save_job_link_choice("c", body))["choice"] == "yes"
    assert log[-1][1] == {"cid": "c", "job_id": JOB, "choice": "yes"}
    other = jobs_router.JobLinkChoiceRequest(job_id=OTHER_JOB, choice="yes")
    with pytest.raises(HTTPException) as error:
        await jobs_router.save_job_link_choice("c", other)
    assert error.value.status_code == 404
    assert len(log) == 1


# --- Eve's greeting --------------------------------------------------------


def _use_chat(monkeypatch, candidate, answers=(), *, question="Which city?"):
    log = []

    async def row(_candidate_id):
        return candidate

    async def context(_candidate_id):
        return eve_v3.ChatContext(
            "base", [], "", eve_v3.KnownFacts(), candidate_name=candidate["name"]
        )

    async def ask(*_args, **_kwargs):
        return question, set()

    service = SimpleNamespace(SessionLocal=_db(answers, log), _get_candidate_row=row)
    monkeypatch.setattr(eve_v3, "_service", lambda: service)
    monkeypatch.setattr(eve_v3, "build_context", context)
    monkeypatch.setattr(eve_v3, "opening_question", ask)
    return log


@pytest.mark.asyncio
async def test_after_a_yes_eve_greets_them_about_the_job(monkeypatch):
    log = _use_chat(
        monkeypatch,
        _candidate(job_link_choices={JOB: "yes"}),
        [("SELECT title, company_name", [("Data Analyst", "Acme")])],
    )
    result = await eve_v3.opening_message("c", "session-1")
    assert result["created"] is True
    assert result["reply"].startswith(
        "Hi Priya, I saw you came here for the Data Analyst role at Acme."
    )
    assert "voice button below" in result["reply"]
    assert result["reply"].endswith("Which city?")
    saved = next(p for sql, p in log if sql.startswith("UPDATE candidate_chat"))
    message = json.loads(saved["message"])[0]
    assert (message["kind"], message["job_id"]) == (job_link.GREETING_KIND, JOB)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "answers"),
    [
        ({}, []),
        ({"job_link_choices": {JOB: "cancel"}}, []),
        ({"job_link_choices": {JOB: "yes"}}, [("messages @>", [(1,)])]),
    ],
)
async def test_no_greeting_before_a_yes_or_twice(monkeypatch, raw, answers):
    _use_chat(monkeypatch, _candidate(**raw), answers)
    assert await eve_v3.job_link_greeting_due("c") is None


@pytest.mark.asyncio
async def test_greeting_is_due_when_the_cached_candidate_misses_the_yes(monkeypatch):
    _use_chat(monkeypatch, _candidate(), [("->'job_link_choices'->>", [("yes",)])])
    assert await eve_v3.job_link_greeting_due("c") == JOB


# --- Existing candidates ---------------------------------------------------


@pytest.mark.asyncio
async def test_signed_in_candidate_opening_a_link_gets_that_job(monkeypatch):
    log, cleared = [], []

    async def invalidate(candidate_id):
        cleared.append(candidate_id)

    db = _db([("SELECT id FROM job_descriptions", [(JOB,)])], log)
    _use_router(monkeypatch, {"id": "c", "raw_data": {}}, db)
    monkeypatch.setattr(auth_router, "SessionLocal", db, raising=False)
    monkeypatch.setattr(auth_router.profile_cache, "invalidate", invalidate)
    body = jobs_router.JobLinkRequest(job_id=JOB)
    assert await jobs_router.open_job_link("c", body) == {"job_id": JOB}
    sql, params = log[-1]
    assert "{linkedin_apply_context}" in sql
    assert json.loads(params["context"])["job_id"] == JOB
    # The next read must not come from the copy cached before the link.
    assert cleared == ["c"]


@pytest.mark.asyncio
async def test_a_link_to_an_unknown_job_is_not_stored(monkeypatch):
    log = []
    _use_router(monkeypatch, {"id": "c", "raw_data": {}}, _db(log=log))
    monkeypatch.setattr(auth_router, "SessionLocal", _db(log=log), raising=False)
    with pytest.raises(HTTPException) as error:
        await jobs_router.open_job_link("c", jobs_router.JobLinkRequest(job_id=JOB))
    assert error.value.status_code == 400
    assert not any(sql.startswith("UPDATE") for sql, _ in log)

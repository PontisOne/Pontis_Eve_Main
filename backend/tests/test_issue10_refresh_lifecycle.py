import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

sys.path.insert(0, str(Path(__file__).parents[1]))

import candidate_job_matching_service as matcher
import server
from qdrant_service import RetrievalDiagnostics, SearchResults


def _empty_results():
    return SearchResults(
        [],
        RetrievalDiagnostics(
            raw_hits=0,
            valid_job_ids=0,
            invalid_job_ids=0,
            unique_job_ids=0,
            duplicate_points_removed=0,
        ),
    )


def _non_empty_results():
    return SearchResults(
        [("job-1", 0.9)],
        RetrievalDiagnostics(
            raw_hits=1,
            valid_job_ids=1,
            invalid_job_ids=0,
            unique_job_ids=1,
            duplicate_points_removed=0,
        ),
    )


def test_healthy_empty_requires_original_diagnostics_and_all_zero_fields():
    assert matcher._healthy_empty_retrieval(_empty_results()) is True
    assert matcher._healthy_empty_retrieval([]) is False
    assert matcher._healthy_empty_retrieval(_non_empty_results()) is False


@pytest.mark.parametrize("field", [
    "raw_hits",
    "valid_job_ids",
    "invalid_job_ids",
    "unique_job_ids",
    "duplicate_points_removed",
])
def test_non_zero_retrieval_diagnostic_is_incomplete(field):
    values = {
        "raw_hits": 0,
        "valid_job_ids": 0,
        "invalid_job_ids": 0,
        "unique_job_ids": 0,
        "duplicate_points_removed": 0,
    }
    values[field] = 1
    result = SearchResults([], RetrievalDiagnostics(**values))
    assert matcher._healthy_empty_retrieval(result) is False


def test_broad_and_target_role_empty_retrievals_require_both_diagnostics():
    assert matcher._healthy_empty_retrieval(_empty_results(), _empty_results()) is True
    assert matcher._healthy_empty_retrieval(_empty_results(), _non_empty_results()) is False


@pytest.mark.asyncio
async def test_trigger_matching_schedules_retry_for_unsuccessful_refresh(monkeypatch):
    scheduled = []

    class PreferencesResult:
        def mappings(self):
            return self

        def fetchone(self):
            return None

    class PreferencesSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, *_args, **_kwargs):
            return PreferencesResult()

    async def get_candidate(_candidate_id):
        return {"matching_profile_revision": 12, "parsing_status": "completed"}

    async def refresh(*_args):
        return False

    async def schedule(*args, **kwargs):
        scheduled.append((args, kwargs))

    monkeypatch.setattr(server, "_get_candidate_row", get_candidate)
    async def profile_strength(*_args):
        return 10

    monkeypatch.setattr(server, "_effective_profile_strength_percent", profile_strength)
    monkeypatch.setattr(server, "SessionLocal", lambda: PreferencesSession())
    monkeypatch.setattr(server, "_schedule_recommendation_refresh_retry", schedule)
    monkeypatch.setattr(matcher, "refresh_candidate_job_matches", refresh)

    result = await server._trigger_matching("c-1")
    assert result.status == "persistence_failed"
    assert scheduled == [
            (("c-1", 12, "persistence_failed"), {"immediate": False})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("parsing_status", ["pending", "failed", None, ""])
async def test_trigger_matching_rejects_incomplete_resume_parsing(
    monkeypatch, parsing_status
):
    refresh = False

    async def get_candidate(_candidate_id):
        return {
            "matching_profile_revision": 12,
            "parsing_status": parsing_status,
        }

    async def unexpected_refresh(*_args, **_kwargs):
        nonlocal refresh
        refresh = True

    monkeypatch.setattr(server, "_get_candidate_row", get_candidate)
    monkeypatch.setattr(matcher, "refresh_candidate_job_matches", unexpected_refresh)

    result = await server._trigger_matching("c-1")

    assert result.status == "profile_not_ready"
    assert result.failure_stage == "resume_parsing_not_completed"
    assert refresh is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        "candidate_missing",
        "profile_not_ready",
        "preference_signal_failed",
        "retrieval_empty",
        "eligibility_rejected",
    ],
)
async def test_trigger_matching_does_not_retry_terminal_results(monkeypatch, status):
    scheduled = []

    async def value(result):
        return result

    class PreferencesResult:
        def mappings(self):
            return self

        def fetchone(self):
            return None

    class PreferencesSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, *_args, **_kwargs):
            return PreferencesResult()

    async def refresh(*_args):
        return matcher.MatchingRefreshResult(
            status,
            "c-1",
            snapshot_revision=12,
            retryable=False,
        )

    monkeypatch.setattr(
        server,
        "_get_candidate_row",
        lambda _id: value(
            {"matching_profile_revision": 12, "parsing_status": "completed"}
        ),
    )
    monkeypatch.setattr(server, "_effective_profile_strength_percent", lambda *_args: value(100))
    monkeypatch.setattr(server, "SessionLocal", lambda: PreferencesSession())
    monkeypatch.setattr(server, "_schedule_recommendation_refresh_retry", lambda *args, **kwargs: scheduled.append((args, kwargs)))
    monkeypatch.setattr(matcher, "refresh_candidate_job_matches", refresh)

    result = await server._trigger_matching("c-1")

    assert result.status == status
    assert scheduled == []


@pytest.mark.asyncio
async def test_trigger_matching_handles_missing_candidate_without_retry(monkeypatch):
    scheduled = []

    async def value(result):
        return result

    monkeypatch.setattr(server, "_get_candidate_row", lambda _id: value(None))
    monkeypatch.setattr(
        server,
        "_schedule_recommendation_refresh_retry",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    result = await server._trigger_matching("missing")

    assert result.status == "candidate_missing"
    assert scheduled == []


@pytest.mark.asyncio
async def test_refresh_wrapper_releases_after_success(monkeypatch):
    released = []

    async def release(*args):
        released.append(args)

    monkeypatch.setattr(matcher, "_release_refresh_lease_safely", release)

    @matcher._lease_safe_refresh
    async def refresh(candidate_id, candidate, SessionLocal):
        matcher._refresh_lease_context.set((SessionLocal, candidate_id, "owner", 4))
        return True

    assert await refresh("c-1", {}, object()) is True
    assert len(released) == 1


@pytest.mark.asyncio
async def test_refresh_wrapper_releases_after_exception_and_preserves_exception(monkeypatch):
    released = []

    async def release(*args):
        released.append(args)

    monkeypatch.setattr(matcher, "_release_refresh_lease_safely", release)

    @matcher._lease_safe_refresh
    async def refresh(candidate_id, candidate, SessionLocal):
        matcher._refresh_lease_context.set((SessionLocal, candidate_id, "owner", 4))
        raise RuntimeError("retrieval failed")

    with pytest.raises(RuntimeError, match="retrieval failed"):
        await refresh("c-1", {}, object())
    assert len(released) == 1


@pytest.mark.asyncio
async def test_refresh_wrapper_releases_after_cancellation(monkeypatch):
    released = []

    async def release(*args):
        released.append(args)

    monkeypatch.setattr(matcher, "_release_refresh_lease_safely", release)

    @matcher._lease_safe_refresh
    async def refresh(candidate_id, candidate, SessionLocal):
        matcher._refresh_lease_context.set((SessionLocal, candidate_id, "owner", 4))
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await refresh("c-1", {}, object())
    assert len(released) == 1


@pytest.mark.asyncio
async def test_release_failure_does_not_replace_refresh_exception(monkeypatch):
    class FailingSession:
        async def __aenter__(self):
            raise RuntimeError("release failed")

        async def __aexit__(self, *_):
            return False

    @matcher._lease_safe_refresh
    async def refresh(candidate_id, candidate, SessionLocal):
        matcher._refresh_lease_context.set((SessionLocal, candidate_id, "owner", 4))
        raise ValueError("original failure")

    with pytest.raises(ValueError, match="original failure"):
        await refresh("c-1", {}, lambda: FailingSession())


@pytest.mark.asyncio
async def test_persistence_fence_rejects_wrong_owner_generation_and_revision():
    class Result:
        def __init__(self, row=None, scalar=None):
            self._row = row
            self._scalar = scalar

        def mappings(self):
            return self

        def fetchone(self):
            return self._row

        def scalar(self):
            return self._scalar

    class Database:
        async def execute(self, statement, params):
            sql = str(statement)
            if "FROM candidate_recommendation_refresh_leases" in sql:
                return Result({
                    "owner_token": "other-owner",
                    "generation": 9,
                    "lease_expires_at": datetime.now(UTC) + timedelta(minutes=1),
                })
            if "matching_profile_revision" in sql:
                return Result(scalar=4)
            return Result()

    assert not await matcher._refresh_persistence_is_current(
        Database(), "c-1", "owner", 4, 4
    )


@pytest.mark.asyncio
async def test_persistence_helper_accepts_db_positional_and_keyword_identity():
    class Result:
        def __init__(self, rows=None, scalar=None):
            self.rows = rows or []
            self.scalar_value = scalar

        def mappings(self):
            return self

        def fetchone(self):
            return self.rows[0] if self.rows else None

        def fetchall(self):
            return self.rows

        def scalar(self):
            return self.scalar_value

    class Database:
        async def execute(self, statement, params):
            sql = str(statement)
            if "SELECT id FROM candidates" in sql:
                return Result([{"id": "c-1"}])
            if "FROM candidate_recommendation_refresh_leases" in sql:
                return Result([{
                    "owner_token": "owner",
                    "generation": 4,
                    "lease_expires_at": datetime.now(UTC) + timedelta(minutes=1),
                }])
            if "matching_profile_revision" in sql:
                return Result(scalar=7)
            if "SELECT job_id, id, tracked_at, hidden_at" in sql:
                return Result([])
            return Result()

    assert await matcher._persist_candidate_recommendations(
        Database(),
        candidate_id="c-1",
        owner_token="owner",
        lease_generation=4,
        snapshot_revision=7,
        ranked_jobs=[],
        experience_ineligible_job_ids=set(),
    ) is False


class _MappingResult:
    def __init__(self, row=None, scalar=None):
        self.row = row
        self.scalar_value = scalar

    def mappings(self):
        return self

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.row or []

    def scalar(self):
        return self.scalar_value


class _RefreshDb:
    def __init__(self, *, candidate=True, lease_row=None, revision=4, fail_commit=False):
        self.candidate = candidate
        self.lease_row = lease_row
        self.revision = revision
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.jobs = {}
        self.fail_commit = fail_commit

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, *_):
        if exc_type is not None:
            self.rollbacks += 1
        return False

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        if "SELECT * FROM candidates" in sql:
            return _MappingResult(
                {
                    "id": "c-1",
                    "matching_profile_revision": self.revision,
                    "current_role": "Engineer",
                    "skills": ["Python"],
                    "work_experience": [],
                    "raw_data": {},
                }
                if self.candidate
                else None
            )
        if "SELECT * FROM candidate_preferences" in sql:
            return _MappingResult(None)
        if "FROM candidate_recommendation_refresh_leases" in sql:
            return _MappingResult(self.lease_row)
        if "FROM job_descriptions" in sql:
            job_id = params.get("jid_0")
            job = self.jobs.get(job_id)
            if not job:
                return _MappingResult([])
            return _MappingResult([
                (
                    job_id,
                    job.get("title", ""),
                    job.get("description", ""),
                    job.get("requirements", ""),
                    job.get("skills", []),
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    None,
                    "",
                    job.get("skills_required", []),
                    {},
                    "",
                )
            ])
        if "matching_profile_revision FROM candidates" in sql:
            return _MappingResult(scalar=self.revision)
        return _MappingResult()

    async def commit(self):
        self.commits += 1
        if self.fail_commit:
            raise RuntimeError("commit failed")

    async def rollback(self):
        self.rollbacks += 1


@pytest.mark.asyncio
async def test_refresh_missing_authoritative_candidate_does_not_acquire_or_persist(monkeypatch):
    db = _RefreshDb(candidate=False)
    acquired = []

    async def acquire(*args):
        acquired.append(args)
        raise AssertionError("lease acquisition must not run")

    monkeypatch.setattr(matcher, "acquire_refresh_lease", acquire)
    result = await matcher.refresh_candidate_job_matches(
        "c-1", {"current_role": "caller data"}, cast(async_sessionmaker[Any], lambda: db)
    )

    assert result.status == "candidate_missing"
    assert acquired == []
    assert not any("candidate_job_recommendations" in sql for sql in db.statements)
    assert not any("last_full_recommendation" in sql for sql in db.statements)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["embedding", "retrieval"])
async def test_refresh_exception_releases_owned_lease(monkeypatch, failure_stage):
    db = _RefreshDb(
        lease_row={
            "owner_token": "owner",
            "generation": 1,
            "lease_expires_at": datetime.now(UTC) + timedelta(minutes=1),
        }
    )
    released = []

    async def acquire(*args):
        db.lease_row["owner_token"] = args[2]
        return type("Lease", (), {"acquired": True, "generation": 1})()

    async def release(*args):
        released.append(args)

    monkeypatch.setattr(matcher, "acquire_refresh_lease", acquire)
    monkeypatch.setattr(matcher, "_release_refresh_lease_safely", release)
    monkeypatch.setattr(matcher, "build_candidate_text", lambda *_: "Engineer Python")
    monkeypatch.setattr(matcher, "candidate_ready_for_matching", lambda *_: (True, "ok"))
    if failure_stage == "embedding":
        monkeypatch.setattr(
            matcher,
            "generate_embedding",
            lambda *_: (_ for _ in ()).throw(RuntimeError("embedding failed")),
        )
    else:
        monkeypatch.setattr(matcher, "generate_embedding", lambda *_: [0.1])
        monkeypatch.setattr(
            matcher,
            "search_job_chunks",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("qdrant failed")),
        )

    result = await matcher.refresh_candidate_job_matches(
            "c-1", {}, cast(async_sessionmaker[Any], lambda: db)
        )

    assert len(released) == 1
    assert released[0][1] == "c-1"
    assert released[0][3] == 1
    assert result.status == "retrieval_failed"


@pytest.mark.asyncio
async def test_refresh_scoring_exception_releases_owned_lease(monkeypatch):
    db = _RefreshDb(
        lease_row={
            "owner_token": "owner",
            "generation": 1,
            "lease_expires_at": datetime.now(UTC) + timedelta(minutes=1),
        }
    )
    db.candidate = True
    released = []

    async def acquire(*args):
        db.lease_row["owner_token"] = args[2]
        return type("Lease", (), {"acquired": True, "generation": 1})()

    async def release(*args):
        released.append(args)

    async def renew(*args):
        return True

    monkeypatch.setattr(matcher, "acquire_refresh_lease", acquire)
    monkeypatch.setattr(matcher, "_release_refresh_lease_safely", release)
    monkeypatch.setattr(matcher, "renew_refresh_lease", renew)
    monkeypatch.setattr(matcher, "build_candidate_text", lambda *_: "Engineer Python")
    monkeypatch.setattr(matcher, "candidate_ready_for_matching", lambda *_: (True, "ok"))
    monkeypatch.setattr(matcher, "generate_embedding", lambda *_: [0.1])
    monkeypatch.setattr(matcher, "search_job_chunks", lambda *_args, **_kwargs: [("job-1", 0.9)])
    db.jobs = {
        "job-1": {
            "title": "Python Engineer",
            "description": "Build Python services.",
            "skills": ["Python"],
        }
    }
    monkeypatch.setattr(
        matcher,
        "_preference_eligibility",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("scoring failed")),
    )

    with pytest.raises(RuntimeError):
        await matcher.refresh_candidate_job_matches(
            "c-1", {}, cast(async_sessionmaker[Any], lambda: db)
        )

    assert len(released) == 1
    assert released[0][3] == 1


@pytest.mark.asyncio
async def test_refresh_commit_exception_releases_lease_and_rolls_back(monkeypatch):
    db = _RefreshDb(
        lease_row={
            "owner_token": "owner",
            "generation": 1,
            "lease_expires_at": datetime.now(UTC) + timedelta(minutes=1),
        },
        fail_commit=True,
    )
    released = []

    async def acquire(*args):
        db.lease_row["owner_token"] = args[2]
        return type("Lease", (), {"acquired": True, "generation": 1})()

    async def release(*args):
        released.append(args)

    monkeypatch.setattr(matcher, "acquire_refresh_lease", acquire)
    monkeypatch.setattr(matcher, "_release_refresh_lease_safely", release)

    with pytest.raises(RuntimeError, match="commit failed"):
        await matcher.refresh_candidate_job_matches(
            "c-1", {}, cast(async_sessionmaker[Any], lambda: db)
        )

    assert len(released) == 1
    assert released[0][1] == "c-1"
    assert released[0][3] == 1
    assert db.rollbacks == 1


@pytest.mark.asyncio
async def test_refresh_lease_contention_skips_retrieval_and_persistence(monkeypatch):
    db = _RefreshDb(
        lease_row=None,
    )
    retrieved = []

    async def acquire(*args):
        return type("Lease", (), {"acquired": False, "generation": None})()

    monkeypatch.setattr(matcher, "acquire_refresh_lease", acquire)
    monkeypatch.setattr(
        matcher,
        "search_job_chunks",
        lambda *args, **kwargs: retrieved.append(True),
    )
    result = await matcher.refresh_candidate_job_matches("c-1", {}, cast(async_sessionmaker[Any], lambda: db))

    assert result.status == "lease_contention"
    assert retrieved == []
    assert not any("candidate_job_recommendations" in sql for sql in db.statements)
    assert not any("last_full_recommendation" in sql for sql in db.statements)


@pytest.mark.asyncio
async def test_refresh_renewal_failure_prevents_retrieval_persistence(monkeypatch):
    db = _RefreshDb(
        lease_row={
            "owner_token": "owner",
            "generation": 1,
            "lease_expires_at": datetime.now(UTC) + timedelta(minutes=1),
        }
    )
    async def acquire(*args):
        db.lease_row["owner_token"] = args[2]
        return type("Lease", (), {"acquired": True, "generation": 1})()

    async def renew(*args):
        return False

    retrieved = []
    monkeypatch.setattr(matcher, "acquire_refresh_lease", acquire)
    monkeypatch.setattr(matcher, "renew_refresh_lease", renew)
    def record_retrieval(*_args, **_kwargs):
        retrieved.append(True)
        return _non_empty_results()

    monkeypatch.setattr(matcher, "search_job_chunks", record_retrieval)
    monkeypatch.setattr(matcher, "generate_embedding", lambda *args: [0.1])
    monkeypatch.setattr(matcher, "build_candidate_text", lambda *_: "Engineer Python")
    monkeypatch.setattr(matcher, "candidate_ready_for_matching", lambda *_: (True, "ok"))

    result = await matcher.refresh_candidate_job_matches("c-1", {}, cast(async_sessionmaker[Any], lambda: db))
    assert result.status == "lease_failed"
    assert retrieved == [True]
    assert not any("candidate_job_recommendations" in sql for sql in db.statements)
    assert not any("last_full_recommendation" in sql for sql in db.statements)


@pytest.mark.asyncio
async def test_healthy_empty_refresh_does_not_persist_freshness_revision(monkeypatch):
    db = _RefreshDb(
        lease_row={
            "owner_token": "owner",
            "generation": 1,
            "lease_expires_at": datetime.now(UTC) + timedelta(minutes=1),
        }
    )

    async def acquire(*args):
        db.lease_row["owner_token"] = args[2]
        return type("Lease", (), {"acquired": True, "generation": 1})()

    async def renew(*args):
        return True

    monkeypatch.setattr(matcher, "acquire_refresh_lease", acquire)
    monkeypatch.setattr(matcher, "renew_refresh_lease", renew)
    async def release(*args):
        return True

    monkeypatch.setattr(matcher, "release_refresh_lease", release)
    monkeypatch.setattr(matcher, "generate_embedding", lambda *args: [0.1])
    monkeypatch.setattr(matcher, "build_candidate_text", lambda *_: "Engineer Python")
    monkeypatch.setattr(matcher, "candidate_ready_for_matching", lambda *_: (True, "ok"))
    monkeypatch.setattr(matcher, "search_job_chunks", lambda *args, **kwargs: _empty_results())

    result = await matcher.refresh_candidate_job_matches(
        "c-1", {}, cast(async_sessionmaker[Any], lambda: db)
    )
    assert result.status == "retrieval_empty"
    assert not any("last_full_recommendation_refresh_at" in sql for sql in db.statements)
    assert not any("last_full_recommendation_revision" in sql for sql in db.statements)


@pytest.mark.asyncio
async def test_degraded_empty_refresh_does_not_persist_freshness(monkeypatch):
    db = _RefreshDb(
        lease_row={
            "owner_token": "owner",
            "generation": 1,
            "lease_expires_at": datetime.now(UTC) + timedelta(minutes=1),
        }
    )
    degraded = SearchResults(
        [],
        RetrievalDiagnostics(
            raw_hits=1,
            valid_job_ids=0,
            invalid_job_ids=1,
            unique_job_ids=0,
            duplicate_points_removed=0,
        ),
    )
    async def acquire(*args):
        return type("Lease", (), {"acquired": True, "generation": 1})()

    async def renew(*args):
        return True

    monkeypatch.setattr(matcher, "acquire_refresh_lease", acquire)
    monkeypatch.setattr(matcher, "renew_refresh_lease", renew)
    monkeypatch.setattr(matcher, "generate_embedding", lambda *args: [0.1])
    monkeypatch.setattr(matcher, "build_candidate_text", lambda *_: "Engineer Python")
    monkeypatch.setattr(matcher, "candidate_ready_for_matching", lambda *_: (True, "ok"))
    monkeypatch.setattr(matcher, "search_job_chunks", lambda *args, **kwargs: degraded)

    result = await matcher.refresh_candidate_job_matches(
        "c-1", {}, cast(async_sessionmaker[Any], lambda: db)
    )
    assert result.status == "retrieval_failed"
    assert not any("last_full_recommendation" in sql for sql in db.statements)

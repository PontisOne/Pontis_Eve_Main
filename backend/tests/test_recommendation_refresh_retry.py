from pathlib import Path
import sys
import asyncio

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import candidate_job_matching_service as matcher
from app.workers import retry as retry_worker_module
from app.jobs import service as jobs_service
import server


def test_retry_policy_is_bounded_and_exponential():
    assert server._RECOMMENDATION_RETRY_DELAYS == [30, 60, 120, 300, 900, 1800]
    assert server._RECOMMENDATION_RETRY_MAX_ATTEMPTS == 6


def test_retry_migration_contains_durable_revision_and_claim_state():
    migration = Path(__file__).parents[1] / "migrations" / (
        "20261203_candidate_recommendation_refresh_retries.sql"
    )
    sql = migration.read_text(encoding="utf-8")
    for field in (
        "target_revision",
        "attempt_count",
        "next_retry_at",
        "last_error",
        "claim_token",
        "claimed_at",
    ):
        assert field in sql
    assert "FOR UPDATE SKIP LOCKED" not in sql


def test_retry_worker_claim_uses_fencing_and_recovery_constants():
    source = Path(server.__file__).read_text(encoding="utf-8")
    assert "FOR UPDATE SKIP LOCKED" in source
    assert "candidate_recommendation_refresh_retries" in source
    assert "superseded_by_newer_revision" in source
    assert str(server._RECOMMENDATION_RETRY_CLAIM_TIMEOUT_SECONDS) in source


def test_retry_worker_has_independent_subsystem_exception_boundaries():
    source = (Path(__file__).parents[1] / "app/workers/retry.py").read_text(encoding="utf-8")
    worker = source[source.index("async def retry_worker") :]
    assert worker.count("except asyncio.CancelledError") == 2
    assert "outbound event worker error" in worker
    assert "recommendation refresh worker error" in worker
    assert "for eid in due" in worker
    assert "for retry in await _claim_due_recommendation_refreshes()" in worker


def test_retry_worker_handles_each_recommendation_failure_individually():
    source = (Path(__file__).parents[1] / "app/workers/retry.py").read_text(encoding="utf-8")
    worker = source[source.index("async def retry_worker") :]
    individual_block = worker[worker.index("for retry in await") :]
    assert "try:" in individual_block
    assert "except Exception as exc:" in individual_block
    assert "_fail_recommendation_refresh_retry(" in individual_block


class _Rows:
    def fetchall(self):
        return []


class _OutboundSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, *_args, **_kwargs):
        return _Rows()


_MISSING = object()


async def _run_one_refresh_retry(monkeypatch, result, *, candidate=_MISSING):
    failed = []
    completed = []
    rescheduled = []
    scheduled = []

    retry_row = {
        "candidate_id": "c-1",
        "target_revision": 7,
        "attempt_count": 1,
        "claim_token": "claim-token",
    }

    monkeypatch.setattr(retry_worker_module, "SessionLocal", lambda: _OutboundSession())
    monkeypatch.setattr(retry_worker_module, "_attempt_delivery", lambda *_args: _async_noop())
    monkeypatch.setattr(
        retry_worker_module,
        "_claim_due_recommendation_refreshes",
        lambda: _async_value([retry_row]),
    )
    monkeypatch.setattr(
        retry_worker_module,
        "_get_candidate_row",
        lambda _candidate_id: _async_value(
            {"matching_profile_revision": 7} if candidate is _MISSING else candidate
        ),
    )
    monkeypatch.setattr(retry_worker_module, "_trigger_matching", lambda *_args: _async_value(result))
    monkeypatch.setattr(
        retry_worker_module,
        "_fail_recommendation_refresh_retry",
        lambda *args: _record(failed, args),
    )
    monkeypatch.setattr(
        retry_worker_module,
        "_terminate_recommendation_refresh_retry",
        lambda *args: _record(failed, args),
    )
    monkeypatch.setattr(
        retry_worker_module,
        "_complete_recommendation_refresh_retry",
        lambda *args, **kwargs: _record(completed, (args, kwargs)),
    )
    monkeypatch.setattr(
        retry_worker_module,
        "_reschedule_contention_retry",
        lambda *args: _record(rescheduled, args),
    )
    monkeypatch.setattr(
        retry_worker_module,
        "_schedule_recommendation_refresh_retry",
        lambda *args, **kwargs: _record(scheduled, (args, kwargs)),
    )

    async def stop(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(retry_worker_module.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await retry_worker_module.retry_worker()
    return failed, completed, rescheduled, scheduled


async def _async_value(value):
    return value


async def _async_noop(*_args, **_kwargs):
    return None


async def _record(target, value):
    target.append(value)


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
async def test_retry_worker_terminates_terminal_results(monkeypatch, status):
    result = matcher.MatchingRefreshResult(status, "c-1", retryable=False)
    failed, completed, rescheduled, scheduled = await _run_one_refresh_retry(
        monkeypatch, result
    )

    assert len(failed) == 1
    assert failed[0][3] == status
    assert completed == []
    assert rescheduled == []
    assert scheduled == []


@pytest.mark.asyncio
async def test_retry_worker_handles_missing_candidate_without_attribute_error(monkeypatch):
    failed, completed, rescheduled, scheduled = await _run_one_refresh_retry(
        monkeypatch, matcher.MatchingRefreshResult("candidate_missing", "c-1", retryable=False),
        candidate=None,
    )

    assert failed[0][3] == "candidate_missing"
    assert completed == []
    assert rescheduled == []
    assert scheduled == []


@pytest.mark.asyncio
async def test_retry_worker_reschedules_retryable_failure(monkeypatch):
    failed, completed, rescheduled, scheduled = await _run_one_refresh_retry(
        monkeypatch,
        matcher.MatchingRefreshResult("retrieval_failed", "c-1", retryable=True),
    )

    assert failed[0][4] == "retrieval_failed"
    assert failed[0][2] == 2
    assert completed == []
    assert rescheduled == []
    assert scheduled == []


@pytest.mark.asyncio
async def test_retry_worker_contention_does_not_count_as_normal_failure(monkeypatch):
    failed, completed, rescheduled, scheduled = await _run_one_refresh_retry(
        monkeypatch,
        matcher.MatchingRefreshResult("lease_contention", "c-1", retryable=True),
    )

    assert failed == []
    assert completed == []
    assert rescheduled == [("c-1", 7)]
    assert scheduled == []


@pytest.mark.asyncio
async def test_retry_worker_does_not_complete_newer_snapshot_as_claimed_revision(monkeypatch):
    failed, completed, rescheduled, scheduled = await _run_one_refresh_retry(
        monkeypatch,
        matcher.MatchingRefreshResult("completed", "c-1", snapshot_revision=8, retryable=False),
    )

    assert failed == []
    assert completed[0][0][:2] == ("c-1", 7)
    assert completed[0][1]["last_error"] == "superseded_by_newer_revision"
    assert scheduled[0][0][:2] == ("c-1", 8)
    assert rescheduled == []


class _StatusDB:
    def __init__(self):
        self.statements = []
        self.params = []
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, statement, params):
        self.statements.append(str(statement))
        self.params.append(params)

    async def commit(self):
        self.commits += 1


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
async def test_terminal_retry_transition_persists_failed_status(monkeypatch, status):
    db = _StatusDB()
    monkeypatch.setattr(jobs_service, "SessionLocal", lambda: db)

    await jobs_service._terminate_recommendation_refresh_retry(
        "candidate-1", 7, "claim-token", status
    )

    assert db.params[0]["error"] == status
    assert "SET status = 'failed'" in db.statements[0]
    assert db.commits == 1


@pytest.mark.asyncio
async def test_retryable_transition_uses_pending_until_six_attempts(monkeypatch):
    db = _StatusDB()
    monkeypatch.setattr(jobs_service, "SessionLocal", lambda: db)

    await jobs_service._fail_recommendation_refresh_retry(
        "candidate-1", 7, jobs_service._RECOMMENDATION_RETRY_MAX_ATTEMPTS - 1,
        "claim-token", "temporary",
    )
    assert db.params[0]["status"] == "pending"
    assert "SET status = :status" in db.statements[0]

    await jobs_service._fail_recommendation_refresh_retry(
        "candidate-1", 7, jobs_service._RECOMMENDATION_RETRY_MAX_ATTEMPTS,
        "claim-token", "temporary",
    )
    assert db.params[1]["status"] == "failed"


@pytest.mark.asyncio
async def test_retry_completion_requires_running_claim_token(monkeypatch):
    db = _StatusDB()
    monkeypatch.setattr(jobs_service, "SessionLocal", lambda: db)

    await jobs_service._complete_recommendation_refresh_retry(
        "candidate-1", 7, "claim-token"
    )

    statement = db.statements[0]
    assert "status = 'running'" in statement
    assert "claim_token = CAST(:token AS uuid)" in statement
    assert "status = 'pending'" not in statement
    assert db.params[0] == {
        "cid": "candidate-1",
        "revision": 7,
        "token": "claim-token",
        "last_error": None,
    }
    assert db.commits == 1

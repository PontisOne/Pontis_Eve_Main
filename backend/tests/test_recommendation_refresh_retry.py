from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parents[1]))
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

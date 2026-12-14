"""Contract tests for the single matching-profile revision fence."""

import inspect
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

import candidate_job_matching_service as matcher
import app.chat.service as chat_service
import server


class _Result:
    def __init__(self, row=None, scalar=None):
        self._row = row
        self._scalar = scalar

    def mappings(self):
        return self

    def fetchone(self):
        return self._row

    def scalar(self):
        return self._scalar


class _RevisionDatabase:
    def __init__(self, revision=4):
        self.revision = revision
        self.calls = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.calls.append((sql, params or {}))
        if "RETURNING matching_profile_revision" in sql:
            self.revision += 1
            return _Result({"matching_profile_revision": self.revision})
        return _Result()


@pytest.mark.asyncio
async def test_matching_revision_invalidation_is_one_atomic_update_and_retry_schedule():
    db = _RevisionDatabase()

    await server._increment_matching_profile_revision(db, "candidate-1")

    assert db.revision == 5
    assert len(db.calls) == 2
    invalidation_sql, invalidation_params = db.calls[0]
    retry_sql, retry_params = db.calls[1]
    assert invalidation_params == {"cid": "candidate-1"}
    assert "matching_profile_revision = COALESCE" in invalidation_sql
    assert "last_full_recommendation_refresh_at = NULL" in invalidation_sql
    assert "last_full_recommendation_revision = NULL" in invalidation_sql
    assert "INSERT INTO candidate_recommendation_refresh_retries" in retry_sql
    assert retry_params == {"cid": "candidate-1", "revision": 5, "debounce": 8}


def test_refresh_captures_revision_after_authoritative_candidate_and_preferences():
    source = inspect.getsource(matcher.refresh_candidate_job_matches)

    candidate_load = source.index('SELECT * FROM candidates WHERE id = :cid LIMIT 1')
    preference_load = source.index('SELECT * FROM candidate_preferences WHERE candidate_id = :cid LIMIT 1')
    revision_capture = source.index('snapshot_revision = int(candidate.get("matching_profile_revision") or 0)')
    lease_acquire = source.index('lease = await acquire_refresh_lease(')

    assert candidate_load < preference_load < revision_capture < lease_acquire


def test_persistence_fence_precedes_recommendation_writes_and_freshness_update():
    source = inspect.getsource(matcher._persist_candidate_recommendations)

    candidate_lock = source.index('SELECT id FROM candidates WHERE id = :cid FOR UPDATE')
    lease_check = source.index('SELECT generation, owner_token, lease_expires_at')
    revision_check = source.index('SELECT matching_profile_revision FROM candidates WHERE id = :cid')
    first_recommendation_write = min(
        index
        for index in (
            source.find('UPDATE candidate_job_recommendations'),
            source.find('INSERT INTO candidate_job_recommendations'),
        )
        if index >= 0
    )
    freshness_update = source.index('last_full_recommendation_refresh_at = NOW()')

    assert candidate_lock < lease_check < revision_check < first_recommendation_write
    assert first_recommendation_write < freshness_update
    assert 'await db.commit()' not in source


def test_stale_refresh_returns_before_hiding_or_marking_freshness():
    source = inspect.getsource(matcher._persist_candidate_recommendations)
    fence = source.index('if (\n        not lease_row')
    hide_write = source.index('SET hidden_at = COALESCE')
    freshness_update = source.index('last_full_recommendation_refresh_at = NOW()')

    assert fence < hide_write < freshness_update


def test_matching_snapshot_hash_is_deterministic_and_order_insensitive():
    base = {
        "skills": ["Python", "FastAPI"],
        "experience_years": 2,
        "total_experience_years": 2,
        "opportunity_type": "jobs",
        "work_experience": [
            {"title": "Backend Developer", "start_date": "2022", "skills": ["Python"]}
        ],
        "raw_data": {"primary_target_role": "Backend Developer"},
        "_prefs_row": {
            "preferred_roles": ["Backend Developer", "Python Developer"],
            "preferred_locations": ["Hyderabad", "Bengaluru"],
            "remote_preference": "Remote",
            "willing_to_relocate": False,
            "employment_types": ["Full-time", "Contract"],
        },
    }
    equivalent = {
        **base,
        "skills": ["FastAPI", "Python"],
        "_prefs_row": {
            **base["_prefs_row"],
            "preferred_roles": ["Python Developer", "Backend Developer"],
            "preferred_locations": ["Bengaluru", "Hyderabad"],
            "employment_types": ["Contract", "Full-time"],
        },
    }
    changed = {**equivalent, "_prefs_row": {**equivalent["_prefs_row"], "willing_to_relocate": True}}

    assert matcher._matching_snapshot_hash(base) == matcher._matching_snapshot_hash(equivalent)
    assert matcher._matching_snapshot_hash(base) != matcher._matching_snapshot_hash(changed)


def test_batch_migration_keeps_legacy_recommendations_nullable():
    migration = Path(__file__).parents[1] / "migrations" / "20261213_recommendation_batches.sql"
    sql = migration.read_text(encoding="utf-8")

    assert "CREATE TABLE IF NOT EXISTS candidate_recommendation_batches" in sql
    assert "snapshot_revision BIGINT NOT NULL" in sql
    assert "snapshot_hash CHAR(64) NOT NULL" in sql
    assert "ADD COLUMN IF NOT EXISTS batch_id UUID NULL" in sql
    assert "ON DELETE SET NULL" in sql


def test_active_chat_recommendation_tool_uses_shared_batch_boundary():
    source = inspect.getsource(chat_service._execute_chat_search_tool)

    assert "get_current_recommendation_batch_state" in source
    assert "cjr.batch_id = CAST(:batch_id AS uuid)" in source
    assert 'if tool_name == "get_recommended_jobs"' in source


def test_legacy_chat_recommendation_injection_remains_disabled():
    source = Path(chat_service.__file__).read_text(encoding="utf-8")

    assert 'if False and request.candidate_id and _is_job_search_request' in source

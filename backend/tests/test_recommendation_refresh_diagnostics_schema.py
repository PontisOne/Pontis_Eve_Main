from pathlib import Path

import json

import pytest


ROOT = Path(__file__).parents[1]
MIGRATION = ROOT / "migrations/20261217_recommendation_refresh_diagnostics.sql"


def test_refresh_diagnostics_migration_is_additive_and_indexed():
    sql = MIGRATION.read_text(encoding="utf-8")

    assert "CREATE TABLE IF NOT EXISTS candidate_recommendation_refresh_diagnostics" in sql
    assert "candidate_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE" in sql
    assert "refresh_correlation_id TEXT NOT NULL" in sql
    assert "stage_counts JSONB NOT NULL" in sql
    assert "rejection_reasons JSONB NOT NULL" in sql
    assert "execution_status TEXT NOT NULL" in sql
    assert "uq_candidate_recommendation_refresh_diagnostics_refresh" in sql
    assert "idx_candidate_recommendation_refresh_diagnostics_candidate" in sql


def test_refresh_diagnostics_migration_is_registered_in_order():
    from app.db.migrations import migration_files

    names = [path.name for path in migration_files(ROOT / "migrations")]
    assert MIGRATION.name in names
    assert names.index(MIGRATION.name) < names.index("20261219_candidate_profile_changes.sql")


class _DiagnosticSession:
    def __init__(self):
        self.params = None
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, _query, params):
        self.params = params

    async def commit(self):
        self.committed = True


@pytest.mark.asyncio
async def test_refresh_diagnostic_maps_stage_counts_without_influencing_matching():
    from candidate_job_matching_service import _store_refresh_diagnostic

    session = _DiagnosticSession()

    class _Factory:
        def __call__(self):
            return session

    await _store_refresh_diagnostic(
        _Factory(),
        candidate_id="candidate",
        snapshot_revision=4,
        correlation_id="refresh",
        execution_status="completed",
        telemetry={
            "retrieval": {
                "broad_raw_hits": 10,
                "broad_unique_jobs": 8,
                "broad_invalid_job_ids": 1,
                "target_role_raw_hits": 3,
                "merged_unique_jobs": 9,
            },
            "database_validation": {
                "retrieved_jobs_missing_from_postgres": 2,
                "lifecycle_visible_jobs": 7,
            },
            "eligibility": {
                "experience_accepted": 5,
                "experience_rejections": 2,
                "preference_accepted": 4,
                "preference_rejections": 3,
                "skill_role_accepted": 3,
                "combined_skill_role_rejections": 1,
                "rejection_reasons": {"location": 3},
            },
            "ranking": {
                "target_role_input": 3,
                "count_after_target_role_narrowing": 2,
                "location_policy_input": 2,
                "count_after_location_policy": 1,
                "final_ranking_input": 1,
                "selected_for_persistence": 1,
            },
            "persistence": {"persisted_count": 1},
        },
        final_recommendation_count=1,
    )

    assert session.committed is True
    counts = json.loads(session.params["stage_counts"])
    assert counts["qdrant_raw_points"] == 10
    assert counts["qdrant_unique_jobs"] == 9
    assert counts["postgres_overlap"] == 7
    assert counts["target_role_rejected"] == 1
    assert counts["location_policy_rejected"] == 1
    assert counts["successfully_persisted"] == 1


@pytest.mark.asyncio
async def test_refresh_diagnostic_storage_failure_is_best_effort():
    from candidate_job_matching_service import _store_refresh_diagnostic

    class _FailingFactory:
        def __call__(self):
            raise RuntimeError("diagnostics unavailable")

    await _store_refresh_diagnostic(
        _FailingFactory(),
        candidate_id="candidate",
        snapshot_revision=1,
        correlation_id="refresh-failed-storage",
        execution_status="failed",
        telemetry={},
    )

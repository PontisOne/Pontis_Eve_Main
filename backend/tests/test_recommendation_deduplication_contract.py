"""Regression contracts for retained recommendation canonicalization."""

import inspect

import app.jobs.router as jobs_router
import candidate_job_matching_service as matcher


def test_recommendation_read_selects_one_canonical_row_per_job_before_claiming():
    source = inspect.getsource(jobs_router.get_candidate_jobs)
    selection = source.index("ROW_NUMBER() OVER")
    claim = source.index("await _claim_daily_job_access(")

    assert "PARTITION BY cjr.job_id" in source
    assert "candidate_daily_job_access access" in source
    assert "access.access_date = :access_date" in source
    assert "cjr.batch_id = CAST(:batch_id AS uuid)" in source
    assert "cjr.recommendation_rank ASC NULLS LAST" in source
    assert "cjr.generated_at DESC NULLS LAST" in source
    assert selection < claim


def test_canonical_order_prefers_access_then_current_batch_then_deterministic_ties():
    source = inspect.getsource(jobs_router.get_candidate_jobs)
    access = source.index("CASE WHEN EXISTS")
    current_batch = source.index("CASE WHEN cjr.batch_id")
    rank = source.index("cjr.recommendation_rank ASC NULLS LAST")
    generated = source.index("cjr.generated_at DESC NULLS LAST")
    recommendation_id = source.index("cjr.id DESC")

    assert access < current_batch < rank < generated < recommendation_id


def test_refresh_is_additive_and_does_not_delete_or_hide_absent_rows():
    source = inspect.getsource(matcher._persist_candidate_recommendations)
    marker = "# A refresh is additive."
    assert marker in source
    additive_block = source[source.index(marker) : source.index("await db.execute", source.index(marker))]
    assert "UPDATE candidate_job_recommendations" not in additive_block
    assert "DELETE" not in additive_block


def test_visibility_and_access_guards_remain_in_canonical_read_path():
    source = inspect.getsource(jobs_router.get_candidate_jobs)
    canonical = source[source.index("ROW_NUMBER() OVER") : source.index("stored_rows =")]
    assert "cjr.hidden_at IS NULL" in canonical
    assert "COALESCE(jd.opportunity_type, 'jobs')" in canonical
    assert "candidate_visible_where(\"jd\")" in source
    assert "FREE_DAILY_JOB_LIMIT" not in source[source.index("await _claim_daily_job_access(") :]

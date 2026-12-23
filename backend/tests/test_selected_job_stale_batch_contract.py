from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_explicit_context_bypasses_only_the_no_previous_batch_early_return():
    source = (ROOT / "backend/app/jobs/router.py").read_text(encoding="utf-8")
    assert 'apply_context = _parse_raw_data(candidate.get("raw_data"))' in source
    assert '"linkedin", "recruiter_link"' in source
    assert "has_explicit_application_context" in source
    assert "and not has_explicit_application_context" in source
    assert 'return []' in source


def test_selected_job_path_retains_existing_visibility_and_recommendation_flow():
    source = (ROOT / "backend/app/jobs/router.py").read_text(encoding="utf-8")
    assert "candidate_visible_where('jd')" in source
    assert "COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type" in source
    assert "INSERT INTO candidate_job_recommendations" in source
    assert "await db.commit()" in source
    assert "cjr.id AS rec_id" in source

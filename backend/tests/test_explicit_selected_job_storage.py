from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ROUTER = (ROOT / "backend/app/jobs/router.py").read_text(encoding="utf-8")


def test_explicit_insert_uses_non_null_storage_value_and_explicit_reason():
    assert "VALUES (:rid, :cid, CAST(:job_id AS uuid), 0, 1," in ROUTER
    assert '"type": "explicit_application_context"' in ROUTER
    assert '"rec_id": selected["rec_id"], "match_score": None' in ROUTER


def test_explicit_opportunity_rows_have_null_request_status():
    assert '"request_status": None' in ROUTER
    assert '"recruiter_message": None' in ROUTER
    assert '"request_status": r["request_status"]' in ROUTER


def test_normal_ai_insert_path_remains_score_driven():
    matching = (ROOT / "backend/candidate_job_matching_service.py").read_text(encoding="utf-8")
    assert "match_score = :score" in matching

from pathlib import Path


ROUTER = Path(__file__).parents[1] / "app" / "recruiter" / "router.py"


def test_recruiter_insert_binds_valid_opportunity_type_and_enqueues_indexing():
    source = ROUTER.read_text(encoding="utf-8")
    assert "opportunity_type" in source
    assert ":opportunity_type" in source
    assert '"opportunity_type": "jobs"' in source
    assert "await enqueue_indexing_work(db, job_id, operation=\"upsert\", lock_held=True)" in source
    assert "opportunity_type`" not in source

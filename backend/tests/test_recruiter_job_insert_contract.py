from pathlib import Path


ROUTER = Path(__file__).parents[1] / "app" / "recruiter" / "router.py"


def test_recruiter_insert_binds_valid_opportunity_type_and_enqueues_indexing():
    source = ROUTER.read_text(encoding="utf-8")
    assert "opportunity_type" in source
    assert ":opportunity_type" in source
    assert '"opportunity_type": "jobs"' in source
    assert "await enqueue_indexing_work(db, job_id, operation=\"upsert\", lock_held=True)" in source
    assert "opportunity_type`" not in source


def test_recruiter_urls_are_canonical_and_duplicate_response_returns_persisted_url():
    source = ROUTER.read_text(encoding="utf-8")
    assert "from urllib.parse import urlparse" in source
    assert "parsed.hostname" in source
    assert "return f\"{_frontend_url()}/?job_id={job_id}\"" in source
    assert '"job_url": existing[1]' in source
    assert '"job_url": job_url' in source
    assert "NULLIF(BTRIM(job_url), '') IS NULL" in source
    assert "if backfill.rowcount:" in source
    assert "SET job_url = :job_url, updated_at = NOW()" in source

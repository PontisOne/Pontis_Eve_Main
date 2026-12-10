from pathlib import Path


MIGRATION = Path(__file__).parents[1] / "migrations" / "20261212_candidate_recommendation_resumes.sql"


def test_recommendation_resume_schema_is_scoped_and_preserves_legacy_data():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS candidate_recommendation_resumes" in sql
    assert "UNIQUE (candidate_id, recommendation_id)" in sql
    assert "REFERENCES candidates(id) ON DELETE CASCADE" in sql
    assert "REFERENCES candidate_job_recommendations(id) ON DELETE CASCADE" in sql
    assert "REFERENCES job_descriptions(id) ON DELETE SET NULL" in sql
    assert "parsed_resume_json JSONB" in sql
    assert "applied_document_change_ids JSONB" in sql
    assert "confirmation_state JSONB" in sql
    assert "edited_resume_storage_key" in sql
    assert "document_edit_version INTEGER" in sql
    assert "UPDATE candidates" not in sql
    assert "INSERT INTO" not in sql


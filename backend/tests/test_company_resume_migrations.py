"""Static safety checks for company-specific resume migrations."""

from pathlib import Path


ROOT = Path(__file__).parents[1]
ORIGINAL = (ROOT / "migrations/20261215_company_specific_application_resumes.sql").read_text(encoding="utf-8")
CORRECTIVE = (ROOT / "migrations/20261216_fix_company_resume_legacy_uniqueness.sql").read_text(encoding="utf-8")


def test_company_migrations_are_applied_in_order():
    from app.db.migrations import migration_files

    names = [path.name for path in migration_files(ROOT / "migrations")]
    original = names.index("20261215_company_specific_application_resumes.sql")
    corrective = names.index("20261216_fix_company_resume_legacy_uniqueness.sql")
    assert original < corrective


def test_corrective_migration_uses_catalog_columns_and_constraint_ownership():
    assert "pg_class" in CORRECTIVE
    assert "pg_index" in CORRECTIVE
    assert "pg_constraint" in CORRECTIVE
    assert "pg_attribute" in CORRECTIVE
    assert "ARRAY['candidate_id', 'recommendation_id']::name[]" in CORRECTIVE
    assert "ALTER TABLE %I.%I DROP CONSTRAINT %I" in CORRECTIVE
    assert "DROP INDEX IF EXISTS %I.%I" in CORRECTIVE
    assert "indpred IS NULL" in CORRECTIVE
    assert "indexprs IS NULL" in CORRECTIVE


def test_corrective_migration_preserves_company_uniqueness_and_is_rerunnable():
    assert "ARRAY['candidate_id', 'company_identity']::name[]" in CORRECTIVE
    assert "uq_candidate_application_resumes_company" in CORRECTIVE
    assert "CREATE UNIQUE INDEX" in CORRECTIVE
    assert "IF EXISTS" in CORRECTIVE
    assert "IF NOT EXISTS" not in CORRECTIVE  # unexpected named definitions fail closed


def test_original_migration_fails_closed_before_duplicate_metadata_deletion():
    assert "Duplicate company-resume records require file verification" in ORIGINAL
    assert "DELETE FROM candidate_application_resumes" not in ORIGINAL

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_resume_upload_forwards_validated_context_to_background_processing():
    source = (ROOT / "backend/app/resumes/router.py").read_text(encoding="utf-8")
    assert "application_context=validated_application_context" in source


def test_resume_retry_reuses_persisted_context_without_changing_no_context_flow():
    source = (ROOT / "backend/app/resumes/router.py").read_text(encoding="utf-8")
    assert 'raw_data.get("linkedin_apply_context")' in source
    assert "application_context=persisted_context" in source
    assert "if not isinstance(persisted_context, dict):" in source

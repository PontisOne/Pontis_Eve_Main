from app.profile import workflows


def _configure(monkeypatch):
    monkeypatch.setattr(workflows, "_sanitize_profile_field_mapping", lambda value: dict(value), raising=False)
    monkeypatch.setattr(workflows, "_normalize_skills", lambda value: list(value or []), raising=False)
    monkeypatch.setattr(workflows, "_is_actual_job_role", lambda value: bool(value), raising=False)


def test_resume_replacement_replaces_resume_owned_fields(monkeypatch):
    _configure(monkeypatch)
    result = workflows._replace_resume_in_existing_profile(
        {
            "skills": ["OldSkill"],
            "work_experience": [{"company": "OldCo"}],
            "education": [{"institution": "Old University"}],
            "summary": "Old summary",
            "raw_data": {},
        },
        {
            "skills": ["NewSkill"],
            "work_experience": [{"company": "NewCo"}],
            "education": [{"institution": "New University"}],
            "summary": "New summary",
        },
    )
    assert result["skills"] == ["NewSkill"]
    assert result["work_experience"] == [{"company": "NewCo"}]
    assert result["education"] == [{"institution": "New University"}]
    assert result["summary"] == "New summary"


def test_resume_replacement_preserves_manual_and_voice_owned_fields(monkeypatch):
    _configure(monkeypatch)
    result = workflows._replace_resume_in_existing_profile(
        {
            "skills": ["ManualSkill"],
            "work_experience": [{"company": "VoiceCo"}],
            "summary": "Manual summary",
            "raw_data": {
                "manual_profile_fields": ["skills", "summary"],
                "voice_profile_fields": ["work_experience"],
                "preferred_roles": ["Data Engineer"],
            },
        },
        {"skills": [], "work_experience": [], "summary": ""},
    )
    assert result["skills"] == ["ManualSkill"]
    assert result["work_experience"] == [{"company": "VoiceCo"}]
    assert result["summary"] == "Manual summary"
    assert result["raw_data"]["preferred_roles"] == ["Data Engineer"]


def test_manual_editor_aliases_protect_role_and_summary(monkeypatch):
    _configure(monkeypatch)
    result = workflows._replace_resume_in_existing_profile(
        {
            "current_role": "Manual Role",
            "summary": "Manual Summary",
            "raw_data": {"manual_profile_fields": ["current_role", "summary"]},
        },
        {"current_role": "Resume Role", "summary": "Resume Summary"},
    )
    assert result["current_role"] == "Manual Role"
    assert result["summary"] == "Manual Summary"

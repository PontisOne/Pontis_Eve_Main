import app.jobs.service as jobs


def _parse(value):
    return value if isinstance(value, dict) else {}


def _setup():
    def normalize(values):
        result = []
        for value in values if isinstance(values, list) else [values]:
            if isinstance(value, list):
                result.extend(normalize(value))
            elif isinstance(value, str) and value.strip():
                result.append(value.strip())
        return result

    jobs.configure_dependencies({
        "_parse_raw_data": _parse,
        "_normalize_skills": normalize,
    })


def test_classifies_matched_missing_and_underrepresented_skills():
    _setup()
    candidate = {
        "skills": ["Python", "Docker"],
        "parsed_resume_json": {"skills": ["Python"]},
        "raw_data": {},
        "work_experience": [],
        "projects": [],
    }
    job = {"skills_required": ["Python", "Docker", "AWS"], "skills": []}

    result = jobs.classify_resume_job_skills(candidate, job, {"skills": ["Python"]})
    by_skill = {item["skill"]: item for item in result}

    assert by_skill["Python"]["classification"] == "matched"
    assert by_skill["Docker"]["classification"] == "underrepresented"
    assert by_skill["AWS"]["classification"] == "missing"
    assert by_skill["AWS"]["requires_candidate_confirmation"] is True


def test_preserves_preferred_requirement_type_and_related_evidence():
    _setup()
    candidate = {
        "skills": ["PostgreSQL"],
        "parsed_resume_json": {"skills": []},
        "raw_data": {},
        "work_experience": [],
        "projects": [],
    }
    job = {
        "skills_required": ["SQL"],
        "skills": [],
        "structured_data": {"preferred_skills": ["PostgreSQL"]},
    }

    result = jobs.classify_resume_job_skills(candidate, job, {"skills": []})
    by_skill = {item["skill"]: item for item in result}

    assert by_skill["PostgreSQL"]["requirement_type"] == "preferred"
    assert by_skill["PostgreSQL"]["classification"] == "underrepresented"


def test_rejects_unsupported_or_ambiguous_document_changes():
    _setup()
    context = {
        "candidate": {"skills": ["Python"]},
        "resume": {"current_editable_resume": {"work_experience": [{"company": "Acme"}]}},
        "validated_confirmations": {},
        "conversation": [{"content": "I used Python at Acme"}],
    }
    change = {
        "section": "work_experience",
        "action": "update_entry",
        "target_entry_identifier": "Unknown Co",
        "content": "Added unsupported metric",
        "candidate_evidence": "Python",
        "requires_approval": True,
    }
    import pytest

    with pytest.raises(ValueError):
        jobs.validate_resume_document_changes([change], context)


def test_classification_exposes_category_and_requirement_metadata():
    _setup()
    result = jobs.classify_resume_job_skills(
        {"skills": ["Python"], "parsed_resume_json": {}, "raw_data": {}},
        {"skills_required": ["Python", "FastAPI", "Communication"]},
        {"skills": ["Python"]},
    )
    by_skill = {item["skill"]: item for item in result}

    assert by_skill["FastAPI"]["requirement_name"] == "FastAPI"
    assert by_skill["FastAPI"]["category"] == "technical_skill"
    assert by_skill["FastAPI"]["source"] == "job_requirements"
    assert by_skill["Communication"]["category"] == "professional_competency"


def test_fallback_requirement_parser_rejects_responsibility_fragments():
    _setup()
    description = (
        "Requirements:\n"
        "Python, FastAPI, Communication, can guide partners, end customer, "
        "enablement plan, or path to production, own problems end-to-end"
    )

    extracted = jobs._extract_required_skills_from_jd(description)

    assert "Python" in extracted
    assert "FastAPI" in extracted
    assert "Communication" in extracted
    assert "can guide partners" not in extracted
    assert "end customer" not in extracted
    assert "enablement plan" not in extracted
    assert "or path to production" not in extracted
    assert "own problems end-to-end" not in extracted


def test_recommendation_specific_resume_evidence_isolated_between_recommendations():
    _setup()
    candidate = {
        "skills": [], "parsed_resume_json": {"skills": []}, "raw_data": {"skills": []},
        "work_experience": [], "projects": [], "education": [], "certifications": [],
    }
    job = {"skills_required": ["Python", "Java"], "skills": []}
    before = dict(candidate)
    gaps_a = {item["skill"]: item["classification"] for item in jobs.classify_resume_job_skills(candidate, job, {"skills": ["Python"]})}
    gaps_b = {item["skill"]: item["classification"] for item in jobs.classify_resume_job_skills(candidate, job, {"skills": ["Java"]})}

    assert gaps_a["Python"] == "matched"
    assert gaps_a["Java"] == "missing"
    assert gaps_b["Java"] == "matched"
    assert gaps_b["Python"] == "missing"
    assert candidate == before


def test_skill_removed_from_this_jobs_resume_is_a_gap_again():
    # The uploaded resume still lists Docker, but it was removed for this job.
    _setup()
    candidate = {
        "skills": ["Python", "Docker"],
        "parsed_resume_json": {"skills": ["Python", "Docker"]},
        "raw_data": {},
    }
    job = {"skills_required": ["Python", "Docker"], "skills": []}

    def gaps(resume):
        result = jobs.classify_resume_job_skills(candidate, job, resume)
        return {item["skill"]: item["classification"] for item in result}

    assert gaps({"skills": ["Python"]}) == {
        "Python": "matched",
        "Docker": "underrepresented",
    }

    # Without a resume for this job, the uploaded resume still counts.
    assert gaps(None)["Docker"] == "matched"

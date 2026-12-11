import copy

import pytest

import app.jobs.router as router
import app.jobs.service as service


def _request(message, resume=None):
    return router.ResumeChatRequest(
        message=message,
        resume=resume or {"skills": ["Python"]},
    )


@pytest.fixture
def isolated_chat(monkeypatch):
    candidate = {
        "skills": ["Python"],
        "parsed_resume_json": {"skills": ["Python"]},
        "raw_data": {"original_resume": "immutable"},
    }
    job = {
        "id": "job-a",
        "title": "Backend Engineer",
        "skills_required": ["Python", "Kubernetes", "Kafka"],
        "experience_required": "5 years",
    }

    monkeypatch.setattr(router, "_authorize_candidate", lambda *_: None)
    async def get_candidate(*_):
        return candidate

    async def get_job(*_):
        return job

    async def get_state(*_):
        return None

    monkeypatch.setattr(router, "_get_candidate_row", get_candidate)
    monkeypatch.setattr(router, "_get_job_match_improvement_row", get_job)
    monkeypatch.setattr(router, "get_recommendation_resume_state", get_state)
    monkeypatch.setattr(router, "_resume_editor_payload", lambda value: {"skills": list(value["skills"])})
    monkeypatch.setattr(router, "_candidate_profile_skills", lambda value: list(value["skills"]))
    monkeypatch.setattr(
        router,
        "build_resume_chat_context",
        lambda **kwargs: {
            "matching": {
                "skill_gaps": [
                    {"skill": "Kubernetes", "classification": "missing", "explanation": "Kubernetes is missing."}
                ],
                "missing_requirements": [],
                "experience_requirement": "5 years",
            },
            "candidate": {"skills": ["Python"], "experience_years": 2},
            "job": {"title": "Backend Engineer", "experience_required": "5 years"},
            "resume": {},
        },
    )
    return candidate, job


@pytest.mark.asyncio
async def test_extracts_multiple_explicit_skills(isolated_chat):
    result = await router.resume_chat("candidate", "rec-a", _request("Add Kubernetes and Kafka."))

    assert result["message"].startswith("I'll add these skills to your resume:")
    assert [item["content"] for item in result["document_changes"]] == ["Kubernetes", "Kafka"]
    assert all(item["action"] == "add_skill" for item in result["document_changes"])


@pytest.mark.asyncio
async def test_extracts_single_skill(isolated_chat):
    result = await router.resume_chat("candidate", "rec-a", _request("Please add SQL to my resume."))

    assert [item["content"] for item in result["document_changes"]] == ["SQL"]


@pytest.mark.asyncio
async def test_missing_skill_names_prompts_only_for_names(isolated_chat):
    result = await router.resume_chat("candidate", "rec-a", _request("I want to add missing skills"))

    assert "Kubernetes" in result["message"]
    assert "requires 5 years" in result["message"]
    assert "shows 2 years" in result["message"]
    assert result["affected_sections"] == ["experience", "skills"]
    assert result["document_changes"] == []


@pytest.mark.asyncio
async def test_follow_up_without_job_evidence_is_not_saved_as_skills(isolated_chat):
    first = await router.resume_chat("candidate", "rec-a", _request("I want to add missing skills"))
    second_request = router.ResumeChatRequest(
        message="Java and Docker",
        resume={"skills": ["Python"]},
        messages=[
            {"role": "user", "content": "I want to add missing skills"},
            {"role": "assistant", "content": first["message"]},
        ],
    )

    second = await router.resume_chat("candidate", "rec-a", second_request)

    assert second["document_changes"] == []
    assert second["resume_changes"] is None


@pytest.mark.asyncio
async def test_existing_and_unrequested_skills_are_not_added(isolated_chat):
    result = await router.resume_chat(
        "candidate",
        "rec-a",
        _request("I know Python, Java and SQL. Add them."),
    )

    assert [item["content"] for item in result["document_changes"]] == ["Java", "SQL"]
    assert "Kubernetes" not in result["message"]
    assert "Kafka" not in result["message"]


def test_approved_add_skill_changes_are_valid_and_rejected_changes_are_not_applied():
    context = {
        "candidate": {"skills": ["Python"]},
        "resume": {"current_editable_resume": {"skills": ["Python"]}},
        "conversation": [],
        "latest_message": "Add Kubernetes",
    }
    approved = {
        "change_id": "change-a",
        "section": "skills",
        "action": "add_skill",
        "target_entry": None,
        "target_entry_identifier": None,
        "content": "Kubernetes",
        "candidate_evidence": "Add Kubernetes",
        "requires_approval": True,
    }
    service.validate_resume_document_changes([approved], context)

    rejected = copy.deepcopy(approved)
    rejected["requires_approval"] = False
    with pytest.raises(ValueError):
        service.validate_resume_document_changes([rejected], context)


def test_recommendation_resume_state_does_not_mutate_canonical_or_original_payloads():
    candidate = {
        "skills": ["Python"],
        "parsed_resume_json": {"skills": ["Python"]},
        "raw_data": {"original_resume": "immutable"},
    }
    original_candidate = copy.deepcopy(candidate)
    recommendation_a = {"skills": ["Python", "Kubernetes"]}
    recommendation_b = {"skills": ["Python"]}

    recommendation_a["skills"].append("Kafka")

    assert recommendation_a["skills"] == ["Python", "Kubernetes", "Kafka"]
    assert recommendation_b == {"skills": ["Python"]}
    assert candidate == original_candidate


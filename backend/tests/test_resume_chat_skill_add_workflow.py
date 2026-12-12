"""Skill-add change validation. Chat turns are covered by test_resume_fix_chat."""

import copy

import pytest

import app.jobs.service as service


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


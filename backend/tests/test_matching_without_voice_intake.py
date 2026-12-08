"""Matching readiness must not depend on Voice Intake completion."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

import candidate_job_matching_service as matcher


def test_completed_resume_profile_is_matchable_with_incomplete_voice_intake(monkeypatch):
    monkeypatch.setattr(matcher, "build_candidate_text", lambda _candidate: "Engineer Python")

    ready, reason = matcher.candidate_ready_for_matching(
        {
            "current_role": "Backend Engineer",
            "raw_data": {"voice_intake": {"status": "in_progress"}},
        }
    )

    assert ready is True
    assert reason == "profile_text_available_voice_intake_in_progress"


def test_empty_profile_remains_not_ready_without_voice_intake_requirement(monkeypatch):
    monkeypatch.setattr(matcher, "build_candidate_text", lambda _candidate: "")

    ready, reason = matcher.candidate_ready_for_matching(
        {"raw_data": {"voice_intake": {"status": "in_progress"}}}
    )

    assert ready is False
    assert reason == "empty_candidate_profile_text"

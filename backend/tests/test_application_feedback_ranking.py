"""Candidate application objections influence only matching job attributes."""

import pytest
from pydantic import ValidationError

import candidate_job_matching_service as matching
from app.jobs.router import ApplicationFeedbackRequest


def test_explicit_role_objection_demotes_same_role():
    signals = {
        "application_feedback": [
            {"reason_code": "role_mismatch", "value": "Sales Manager"}
        ]
    }
    assert (
        matching._application_feedback_factor(signals, {"title": "Sales Manager"})
        == 0.7
    )
    assert (
        matching._application_feedback_factor(signals, {"title": "Product Manager"})
        == 1.0
    )


def test_apply_later_does_not_demote_jobs():
    signals = {
        "application_feedback": [
            {"reason_code": "apply_later", "value": "Sales Manager"}
        ]
    }
    assert (
        matching._application_feedback_factor(signals, {"title": "Sales Manager"})
        == 1.0
    )


def test_other_feedback_requires_a_candidate_explanation():
    with pytest.raises(ValidationError):
        ApplicationFeedbackRequest(reason_code="other", note="  ")

"""Regression coverage for deterministic Voice Intake completion state."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server


def _gap_profile():
    return {
        "experience": [
            {
                "title": "Engineer",
                "company": "A",
                "start_date": "2022-01-01",
                "end_date": "2023-06-30",
            },
            {
                "title": "Engineer",
                "company": "B",
                "start_date": "2024-01-01",
                "end_date": "",
            },
        ]
    }


def _gap_notes(question, answer, *, follow_up=None):
    notes = [{"role": "assistant", "text": question, "final": True}]
    if answer is not None:
        notes.append({"role": "user", "text": answer, "final": True})
    if follow_up:
        notes.append({"role": "assistant", "text": follow_up, "final": True})
    return notes


def test_gap_answer_does_not_cross_another_assistant_question():
    gap = server._detect_employment_gap(_gap_profile())
    resume = server._build_voice_intake_resume_from_notes(
        _gap_notes(gap["question"], None, follow_up="Where do you want to work?"),
        "On site",
        candidate_profile=_gap_profile(),
    )
    assert resume["status"] == "in_progress"
    assert resume["employment_gaps"][0].get("answer") in (None, "")


def test_gap_answer_is_explained_and_existing_status_is_normalized():
    gap = server._detect_employment_gap(_gap_profile())
    notes = _gap_notes(gap["question"], "I completed a Java course and cared for family.")
    resume = server._build_voice_intake_resume_from_notes(
        notes,
        candidate_profile=_gap_profile(),
        existing_resume={
            "status": "in_progress",
            "employment_gaps": [{**gap, "status": "unanswered"}],
        },
    )
    assert resume["employment_gaps"][0]["status"] == "explained"
    assert resume["employment_gaps"][0]["answer"]


def test_completion_requires_mandatory_topics_but_not_optional_topics():
    notes = [{"role": "assistant", "text": "Tell me about your background."},
             {"role": "user", "text": "I am an engineer."}]
    mandatory = server._build_voice_intake_resume_from_notes(
        notes,
        llm_analysis={"completed": True, "missing_topics": ["skills_technologies"]},
    )
    optional = server._build_voice_intake_resume_from_notes(
        notes,
        llm_analysis={"completed": True, "missing_topics": ["education_certifications"]},
    )
    assert mandatory["status"] == "in_progress"
    assert optional["status"] == "completed"


def test_polite_closing_does_not_complete_empty_intake():
    resume = server._build_voice_intake_resume_from_notes(
        [{"role": "assistant", "text": "Thanks, have a great day!"}],
        llm_analysis={"completed": True, "next_question": None},
    )
    assert resume["status"] == "in_progress"

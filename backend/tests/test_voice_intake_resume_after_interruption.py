"""A dropped voice intake call resumes from the newest open question.

When the browser dies (power cut, refresh, closed tab), Vapi still sends its
end-of-call report. That report must add the call's answers to the saved
intake without closing it, so the next call picks up where this one stopped.
"""

import asyncio
import copy
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server

ROLE_QUESTION = "What kind of roles are you targeting next?"
SKILLS_QUESTION = "Which skills and technologies do you use most?"
LOCATION_QUESTION = "What's your preferred work location?"


def test_vapi_transcript_speaker_labels_are_parsed():
    notes = server._voice_notes_from_transcript(
        f"AI: {ROLE_QUESTION}\nUser: Backend engineering roles.\n"
        "Bot: Thanks.\nCustomer: Sure."
    )
    assert [note["role"] for note in notes] == [
        "assistant",
        "user",
        "assistant",
        "user",
    ]


def test_vapi_transcript_yields_completed_turns_and_open_question():
    completed, pending = server._voice_intake_turn_pairs(
        None,
        f"AI: {ROLE_QUESTION}\nUser: Backend engineering roles in fintech.\n"
        f"AI: {SKILLS_QUESTION}",
    )
    assert completed == [
        {"question": ROLE_QUESTION, "answer": "Backend engineering roles in fintech."}
    ]
    assert pending == SKILLS_QUESTION


def _run_final_intake(monkeypatch, existing_resume, transcript, provider_event_id):
    candidate = {
        "id": "8b7d3c1e-2f4a-4c55-9a7e-0d1f2a3b4c5d",
        "raw_data": {"voice_intake": copy.deepcopy(existing_resume)},
        "skills": [],
        "work_experience": [],
        "education": [],
        "country": "India",
    }
    saved = {}

    class FakeResult:
        def fetchone(self):
            return None

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, statement, params=None):
            return FakeResult()

        async def commit(self):
            return None

    async def fake_get_candidate_row(_candidate_id):
        return candidate

    async def fake_persist(_candidate_id, _candidate, _voice_data, resume):
        saved["resume"] = copy.deepcopy(resume)
        return None

    async def fake_empty(*_args, **_kwargs):
        return {}

    async def fake_analysis(*_args, **_kwargs):
        # What the intake analysis reports mid-intake: more to ask.
        return {
            "completed": False,
            "next_question": LOCATION_QUESTION,
            "known_topics": ["target_role", "skills_technologies"],
            "missing_topics": ["availability_location"],
        }

    async def fake_certificates(_candidate_id):
        return []

    monkeypatch.setattr(server, "SessionLocal", lambda: FakeSession())
    monkeypatch.setattr(server, "_get_candidate_row", fake_get_candidate_row)
    monkeypatch.setattr(server, "_persist_voice_intake_profile_state", fake_persist)
    monkeypatch.setattr(server, "_load_candidate_certificates", fake_certificates)
    monkeypatch.setattr(server, "_llm_analyze_intake", fake_analysis)
    monkeypatch.setattr(server, "_extract_voice_info", fake_empty)

    asyncio.run(
        server.candidate_voice_intake(
            server.VoiceCandidateIntakeRequest(
                candidate_id=candidate["id"],
                transcript=transcript,
                vapi_call_id="call-2",
                provider_event_id=provider_event_id,
            ),
            authorization=(
                f"Bearer {server._issue_candidate_session_token(candidate['id'])}"
            ),
        )
    )
    return saved["resume"]


def _first_call_resume():
    """State saved after a first call that dropped at the skills question."""
    return {
        "status": "in_progress",
        "completed_turns": [
            {"question": ROLE_QUESTION, "answer": "Backend engineering roles."}
        ],
        "current_question": SKILLS_QUESTION,
        "next_question": "",
        "has_open_question": True,
        "known_topics": ["target_role"],
        "missing_topics": ["skills_technologies", "availability_location"],
    }


def test_dropped_second_call_keeps_intake_open_with_answers_from_both_calls(
    monkeypatch,
):
    # The second call answered skills and was cut off after the candidate's
    # answer, before Eve asked anything else.
    resume = _run_final_intake(
        monkeypatch,
        _first_call_resume(),
        f"AI: Welcome back. Let's pick up where we left off. {SKILLS_QUESTION}\n"
        "User: Python, FastAPI and Postgres mostly.",
        provider_event_id="evt-call-2",
    )

    assert resume["status"] == "in_progress"
    questions = [turn["question"] for turn in resume["completed_turns"]]
    assert questions[0] == ROLE_QUESTION
    assert any("skills" in question.lower() for question in questions[1:])


def test_dropped_call_resumes_from_the_question_it_stopped_on(monkeypatch):
    resume = _run_final_intake(
        monkeypatch,
        _first_call_resume(),
        f"AI: {SKILLS_QUESTION}\nUser: Python, FastAPI and Postgres mostly.\n"
        f"AI: {LOCATION_QUESTION}",
        provider_event_id="evt-call-2",
    )

    assert resume["status"] == "in_progress"
    assert resume["current_question"] == LOCATION_QUESTION
    assert resume["has_open_question"] is True


def test_end_of_call_report_does_not_reopen_a_finished_intake(monkeypatch):
    finished = {
        **_first_call_resume(),
        "status": "completed",
        "current_question": None,
        "next_question": None,
        "has_open_question": False,
    }
    resume = _run_final_intake(
        monkeypatch,
        finished,
        f"AI: {LOCATION_QUESTION}",
        provider_event_id="evt-call-3",
    )

    assert resume["status"] == "completed"
    assert resume["has_open_question"] is False


def test_candidate_ending_the_call_still_finishes_the_intake(monkeypatch):
    # The browser submits /voice/candidate-intake only when the candidate
    # presses End Call; that remains a deliberate finish.
    resume = _run_final_intake(
        monkeypatch,
        _first_call_resume(),
        f"Assistant: {SKILLS_QUESTION}\nCandidate: Python, FastAPI and Postgres.",
        provider_event_id=None,
    )

    assert resume["status"] == "completed"


def _state_after_second_call(call_id):
    """Call 2 answered skills; the open question is now location."""
    return {
        "status": "in_progress",
        "completed_turns": [
            {"question": ROLE_QUESTION, "answer": "Backend engineering roles."},
            {"question": SKILLS_QUESTION, "answer": "Python, FastAPI and Postgres."},
        ],
        "current_question": LOCATION_QUESTION,
        "next_question": "",
        "has_open_question": True,
        "known_topics": ["target_role", "skills_technologies"],
        "missing_topics": ["availability_location"],
        "vapi_call_id": call_id,
    }


def test_late_report_from_an_earlier_call_keeps_the_newest_open_question(
    monkeypatch,
):
    # Call 1's report is retried after the candidate rejoined (call 2) and
    # answered skills. Call 1 ended with skills asked but not answered.
    resume = _run_final_intake(
        monkeypatch,
        _state_after_second_call("call-3"),
        f"AI: {ROLE_QUESTION}\nUser: Backend engineering roles.\nAI: {SKILLS_QUESTION}",
        provider_event_id="evt-call-1",
    )

    assert resume["status"] == "in_progress"
    assert resume["current_question"] == LOCATION_QUESTION
    assert resume["has_open_question"] is True
    assert resume["vapi_call_id"] == "call-3"
    assert len(resume["completed_turns"]) == 2


def test_report_from_the_newest_call_still_moves_the_open_question(monkeypatch):
    resume = _run_final_intake(
        monkeypatch,
        _state_after_second_call("call-2"),
        f"AI: {LOCATION_QUESTION}\nUser: Pune, India.\nAI: What is your notice period?",
        provider_event_id="evt-call-2",
    )

    assert resume["status"] == "in_progress"
    assert resume["current_question"] == "What is your notice period?"
    assert resume["vapi_call_id"] == "call-2"

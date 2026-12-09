from app.chat.service import match_remote_preference
from types import SimpleNamespace

import pytest

from app.profile.eve_ai import AnalystDimension, extract_json, run_writer
from app.voice.service import _cached_voice_analysis, _voice_transcript_hash
import app.chat.service as chat_service


def test_remote_preference_matcher_accepts_single_clear_answer():
    assert match_remote_preference("flexible work") == "flexible"
    assert match_remote_preference("i am telling you that i am open for any thing") == "flexible"
    assert match_remote_preference("remote") == "remote"
    assert match_remote_preference("Remote.") == "remote"
    assert match_remote_preference("hybrid") == "hybrid"
    assert match_remote_preference("on-site") == "onsite"
    assert match_remote_preference("work from home") == "remote"


def test_remote_preference_matcher_rejects_ambiguous_or_unrelated_answers():
    assert match_remote_preference("not remote") is None
    assert match_remote_preference("remote or hybrid") is None
    assert match_remote_preference("I have a company") is None
    assert match_remote_preference("") is None


def test_extract_json_ignores_reasoning_wrapper():
    assert extract_json('<think>hidden</think> {"value":"flexible"}') == {
        "value": "flexible"
    }
    assert extract_json('<think>unfinished {"value":"flexible"}') is None


def test_extract_json_accepts_text_around_object():
    assert extract_json('prefix {"value":"remote"} suffix') == {"value": "remote"}


def test_analyst_evidence_is_truncated():
    item = AnalystDimension(
        id="skills_depth",
        evidence="x" * 700,
        resume_level=1,
        conversation_level=1,
        gap="more detail",
    )
    assert len(item.evidence) == 500


@pytest.mark.asyncio
async def test_writer_fills_missing_display_fields_from_analyst():
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="{}"),
                finish_reason="stop",
            )
        ]
    )

    class Client:
        class chat:
            class completions:
                @staticmethod
                async def create(**_kwargs):
                    return response

    result = await run_writer(
        Client(),
        "sarvam",
        {"ANALYST": {"analyst": {"dimensions": [{"evidence": "Python APIs"}]}}},
    )
    assert result["display"]["highlights"] == ["Python APIs"]
    assert result["display"]["experience"] == []


def test_voice_analysis_cache_reuses_same_normalized_transcript():
    transcript = "  I am a Python developer.  "
    stored = {
        "analysis_cache": {
            "transcript_hash": _voice_transcript_hash("i am a python developer."),
            "result": {"llm_analysis": {"target_direction": "Python"}, "voice_data": {}},
        }
    }
    assert _cached_voice_analysis(stored, transcript)["llm_analysis"]["target_direction"] == "Python"
    assert _cached_voice_analysis(stored, "I am a data scientist.") is None


@pytest.mark.asyncio
async def test_pending_llm_is_primary_for_natural_language_and_cannot_route_other_field(monkeypatch):
    class Response:
        choices = [
            SimpleNamespace(
                message=SimpleNamespace(
                    content='{"intent":"answer","field":"remote_preference","value":"flexible","confidence":0.99}'
                ),
                finish_reason="stop",
            )
        ]

    class Client:
        class chat:
            class completions:
                @staticmethod
                async def create(**_kwargs):
                    return Response()

    monkeypatch.setattr(chat_service, "openai_client", Client(), raising=False)
    monkeypatch.setattr(chat_service, "SARVAM_MODEL", "sarvam-test", raising=False)
    decision, matched_by = await chat_service._resolve_pending_question(
        pending={
            "field": "remote_preference",
            "options": ["remote", "hybrid", "onsite", "flexible"],
            "attempts": 0,
        },
        question="Do you prefer remote, hybrid, on-site, or flexible work?",
        answer="I am open for any thing",
        candidate_id="candidate-test",
        session_id="session-test",
    )
    assert matched_by == "llm"
    assert decision["field"] == "remote_preference"
    assert decision["value"] == "flexible"


@pytest.mark.asyncio
async def test_pending_llm_rejects_wrong_field_and_does_not_create_a_write(monkeypatch):
    class Response:
        choices = [
            SimpleNamespace(
                message=SimpleNamespace(
                    content='{"intent":"answer","field":"remote_preference","value":"remote","confidence":0.99}'
                ),
                finish_reason="stop",
            )
        ]

    class Client:
        class chat:
            class completions:
                @staticmethod
                async def create(**_kwargs):
                    return Response()

    monkeypatch.setattr(chat_service, "openai_client", Client(), raising=False)
    monkeypatch.setattr(chat_service, "SARVAM_MODEL", "sarvam-test", raising=False)
    decision, _ = await chat_service._resolve_pending_question(
        pending={"field": "employment_types", "options": ["full_time", "contract"], "attempts": 0},
        question="Which employment type do you prefer?",
        answer="remote",
        candidate_id="candidate-test",
        session_id="session-test",
    )
    assert decision["value"] == "unclear"

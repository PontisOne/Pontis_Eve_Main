"""Contract tests for the prompt-first analyst, writer and date analysis."""

from __future__ import annotations

import copy
import json
from datetime import date
from types import SimpleNamespace

import pytest

from app.profile import eve_ai, eve_prompts


def _valid_writer_payload() -> dict:
    return {
        "display": {
            "headline": "Associate, EY Canada",
            "summary": "Finance associate focused on real estate modelling.",
            "highlights": ["Built the team's standard Excel model"],
            "experience": [
                {
                    "kind": "job",
                    "title": "Associate",
                    "equivalent_titles": [],
                    "company": "EY Canada",
                    "start": "2020-02",
                    "end": "present",
                    "location": None,
                    "industry": None,
                    "scope": "Financial modelling support.",
                    "bullets": [{"text": "Built DCF models.", "number_status": "none"}],
                    "skills_used": ["Excel"],
                    "counts_toward_experience": "yes",
                }
            ],
            "skills": [
                {
                    "evidence": "Resume: DCF models",
                    "name": "Financial modelling",
                    "also_known_as": [],
                    "source": "resume",
                }
            ],
            "education": [{"credential": "BCom", "institution": None, "year": "2014"}],
        },
        "filters": {
            "base_location": {"city": "Toronto", "region": None, "country": "Canada"},
            "work_modes": ["Remote", "on-site"],
            "target_countries": ["Canada"],
            "work_authorization": [
                {"country": "Canada", "status": "authorized", "detail": None}
            ],
            "licences": [],
            "salary": {
                "min": 120000,
                "max": 160000,
                "currency": "CAD",
                "period": "year",
                "flexible": None,
                "stated_as": "one twenty to one sixty",
            },
            "availability_text": None,
            "available_in_weeks": None,
            "employment_types": ["full-time"],
            "current_level": "Mid",
            "target_levels": [],
            "target_titles": ["Financial Analyst"],
            "industries": [],
            "search_context": None,
        },
        "semantic_documents": [
            {"type": "overview", "ref": None, "text": "The candidate is..."}
        ],
        "to_confirm": [],
        "change_summary": ["Profile created."],
    }


def _client(*contents: str):
    calls: list[dict] = []
    responses = iter(contents)

    class Completions:
        @staticmethod
        async def create(**kwargs):
            calls.append(kwargs)
            content = next(responses)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=content), finish_reason="stop"
                    )
                ]
            )

    return SimpleNamespace(chat=SimpleNamespace(completions=Completions())), calls


def test_prompts_are_the_documented_texts():
    assert eve_ai.ANALYST_PROMPT.startswith(
        "You are the profile analyst for Eve, an AI talent agent."
    )
    assert "Never go above 2 if authorization" in eve_ai.ANALYST_PROMPT
    assert eve_ai.WRITER_PROMPT.startswith(
        "You are the profile writer for Pontis, a hiring platform."
    )
    assert "18. change_summary lists up to five short lines" in eve_ai.WRITER_PROMPT
    assert eve_prompts.CHAT_PROMPT.startswith(
        "# Identity & Purpose\nYou are Eve, an AI talent agent at Pontis."
    )


def test_render_chat_prompt_fills_context_and_never_reinterprets_values():
    prompt = eve_prompts.render_chat_prompt(
        current_date="Thursday, December 10, 2026",
        candidate_name="Asha",
        resume_text="Resume mentions {label} literally",
        voice_transcript="",
        profile_summary="",
        target_titles="",
        strength="64",
        label="Weak",
        system_notes="Already known, do not ask again: based in Pune",
    )
    assert "Today is Thursday, December 10, 2026." in prompt
    assert "Resume mentions {label} literally" in prompt
    assert "Profile strength: 64 percent, Weak" in prompt
    assert "{system notes}" not in prompt


def test_user_messages_follow_the_documented_templates():
    inputs = {
        "RESUME": {"resume_text": "Resume body", "parsed_resume": {"name": "x"}},
        "PREVIOUS_PROFILE": {"display": {}},
        "VOICE_TRANSCRIPT": "Eve: Hi\nCaller: Hello",
        "CHAT_TRANSCRIPT": "Eve: Hi\nCandidate: Hey",
        "NEW_MESSAGES": [{"role": "user", "content": "I moved to Pune"}],
    }
    analyst = eve_ai.format_analyst_message(inputs)
    assert analyst.startswith(
        "RESUME:\nResume body\n\nVOICE_TRANSCRIPT:\nEve: Hi\nCaller: Hello"
    )
    assert "PREVIOUS_PROFILE" not in analyst
    writer = eve_ai.format_writer_message(inputs)
    assert 'PREVIOUS_PROFILE:\n{"display": {}}' in writer
    assert writer.endswith("NEW_MESSAGES:\nI moved to Pune")


@pytest.mark.asyncio
async def test_writer_accepts_valid_output_and_normalises_only_enum_spellings():
    client, calls = _client(json.dumps(_valid_writer_payload()))
    result = await eve_ai.run_writer(client, "sarvam-105b", {"RESUME": "r"})
    assert result["filters"]["work_modes"] == ["remote", "on_site"]
    assert result["filters"]["employment_types"] == ["full_time"]
    assert result["filters"]["current_level"] == "mid"
    assert (
        result["display"]["summary"]
        == "Finance associate focused on real estate modelling."
    )
    assert calls[0]["temperature"] == 0.2
    # Plain JSON mode, with the shape it cannot know otherwise in the prompt.
    assert calls[0]["response_format"] == {"type": "json_object"}
    assert "Exact output shape" in calls[0]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_writer_retries_with_json_object_then_succeeds():
    broken = _valid_writer_payload()
    del broken["display"]["summary"]
    client, calls = _client(json.dumps(broken), json.dumps(_valid_writer_payload()))
    result = await eve_ai.run_writer(client, "sarvam-105b", {"RESUME": "r"})
    assert result["display"]["headline"] == "Associate, EY Canada"
    assert calls[1]["response_format"] == {"type": "json_object"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.pop("filters"),
        lambda p: p["display"].update(summary=None),
        lambda p: p["display"]["experience"][0].update(kind="job_ish"),
        lambda p: p.update(to_confirm=[{"kind": "other", "ask": "a", "why": "b"}] * 4),
    ],
)
async def test_writer_rejects_incomplete_or_invalid_output(mutate):
    payload = _valid_writer_payload()
    mutate(payload)
    client, _ = _client(json.dumps(payload), json.dumps(payload))
    with pytest.raises(ValueError):
        await eve_ai.run_writer(client, "sarvam-105b", {"RESUME": "r"})


@pytest.mark.asyncio
async def test_writer_never_logs_raw_output(caplog):
    payload = _valid_writer_payload()
    payload["display"]["summary"] = "SECRET-CANDIDATE-TEXT"
    client, _ = _client(json.dumps(payload))
    caplog.set_level("DEBUG")
    await eve_ai.run_writer(client, "sarvam-105b", {"RESUME": "r"})
    assert "SECRET-CANDIDATE-TEXT" not in caplog.text


def _analyst_payload(level: int = 3) -> dict:
    return {
        "dimensions": [
            {
                "id": dimension,
                "evidence": "e",
                "resume_level": 1,
                "conversation_level": level,
                "gap": "",
            }
            for dimension in eve_ai.DIMENSIONS
        ]
    }


@pytest.mark.asyncio
async def test_analyst_meter_matches_documented_formula():
    client, calls = _client(json.dumps(_analyst_payload(3)))
    result = await eve_ai.run_analyst(client, "sarvam-105b", {"RESUME": "r"})
    assert result["meter"]["percent"] == 90
    assert result["meter"]["label"] == "Strong"
    assert result["meter"]["roles_open"] is True
    assert result["meter"]["visible_to_adam"] is True
    assert calls[0]["temperature"] == 0.2
    assert calls[0]["reasoning_effort"] is None


@pytest.mark.asyncio
async def test_analyst_with_missing_dimension_is_retried_then_rejected():
    payload = _analyst_payload()
    payload["dimensions"].pop()
    client, _ = _client(json.dumps(payload), json.dumps(payload))
    with pytest.raises(ValueError):
        await eve_ai.run_analyst(client, "sarvam-105b", {"RESUME": "r"})


def test_experience_date_analysis_matches_documented_rules():
    experience = [
        {
            "kind": "job",
            "title": "Analyst",
            "start": "2015-01",
            "end": "2017-12",
            "counts_toward_experience": "yes",
        },
        {
            "kind": "job",
            "title": "Associate",
            "start": "2019-01",
            "end": "2020-06",
            "counts_toward_experience": "yes",
        },
        {
            "kind": "contract_or_freelance",
            "title": "Freelance",
            "start": "2020-01",
            "end": "2020-12",
            "counts_toward_experience": "unconfirmed",
        },
        {
            "kind": "volunteer_or_community",
            "title": "Mentor",
            "start": "2010",
            "end": "2011",
            "counts_toward_experience": "no",
        },
    ]
    result = eve_ai.analyse_experience_dates(
        copy.deepcopy(experience), today=date(2026, 12, 10)
    )
    assert (result["years"], result["months"]) == (4, 6)
    assert result["gaps"] == [(2018 * 12 + 1, 2018 * 12 + 12, 12)]
    assert result["overlaps"] == [("Associate", "Freelance", 6)]
    notes = eve_ai.resume_notes(result)
    assert "Possible gap: January 2018 to December 2018, about 12 months." in notes
    assert "Overlapping dates: Associate and Freelance, about 6 months." in notes


@pytest.mark.asyncio
async def test_writer_drops_stray_top_level_keys():
    payload = _valid_writer_payload()
    payload["counts_toward_experience"] = "yes"
    client, calls = _client(json.dumps(payload))
    result = await eve_ai.run_writer(client, "sarvam-105b", {"RESUME": "r"})
    assert "counts_toward_experience" not in result
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_writer_retries_a_cut_off_answer_as_compact_json_with_more_room():
    calls: list[dict] = []
    outputs = iter(
        [
            ('{"display": {"headline": "cut', "length"),
            ('{"profile": {}}', "stop"),
            (json.dumps(_valid_writer_payload()), "stop"),
        ]
    )

    class Completions:
        @staticmethod
        async def create(**kwargs):
            calls.append(kwargs)
            content, finish = next(outputs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=content), finish_reason=finish
                    )
                ]
            )

    client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    await eve_ai.run_writer(client, "sarvam-105b", {"RESUME": "r"})
    # Strict-schema output is whitespace-padded and often runs out of room, so
    # it is only the last resort after compact JSON mode.
    assert [call["response_format"]["type"] for call in calls] == [
        "json_object",
        "json_object",
        "json_schema",
    ]
    assert calls[1]["max_tokens"] > calls[0]["max_tokens"]


def test_the_saved_profile_is_shown_in_the_writers_own_key_order() -> None:
    # Postgres stores "type" last; copied like that, the writer left it out.
    message = eve_ai.format_writer_message(
        {
            "PREVIOUS_PROFILE": {
                "semantic_documents": [{"ref": None, "text": "x", "type": "skills"}],
                "display": {"skills": [], "summary": "s"},
            }
        }
    )
    assert '{"type": "skills", "ref": null, "text": "x"}' in message
    assert message.index('"summary"') < message.index('"skills": []')

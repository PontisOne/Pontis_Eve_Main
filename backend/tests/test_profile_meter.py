"""Profile Meter rubric, certification persistence and two-line chat replies."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.chat import eve_v3
from app.profile import eve_context, eve_runner, profile_meter
from app.profile.service import certification_key, certification_tombstones
from profile_strength_service import calculate_profile_strength_v2

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _writer(**changes: Any) -> dict[str, Any]:
    writer: dict[str, Any] = {
        "display": {
            "headline": "Backend Engineer at Acme",
            "summary": (
                "Backend engineer with five years building payment APIs in Python "
                "and Go for fintech products."
            ),
            "highlights": ["Cut payment latency by 40 percent"],
            "experience": [
                {
                    "kind": "job",
                    "title": "Backend Engineer",
                    "company": "Acme",
                    "start": "2021-04",
                    "end": "present",
                    "industry": "Fintech",
                    "scope": "Owns the payments API used by 2 million customers",
                    "bullets": [
                        {"text": "Cut p99 latency by 40%", "number_status": "stated"},
                        {
                            "text": "Led the move to Go services",
                            "number_status": "none",
                        },
                    ],
                    "skills_used": ["Python", "Go"],
                }
            ],
            "skills": [
                {"name": name, "evidence": f"Used {name} at Acme", "source": "both"}
                for name in (
                    "Python",
                    "Go",
                    "PostgreSQL",
                    "Kafka",
                    "AWS",
                    "Docker",
                    "Kubernetes",
                    "Redis",
                    "gRPC",
                    "Terraform",
                )
            ],
            "education": [
                {
                    "credential": "B.Tech Computer Science",
                    "institution": "IIT",
                    "year": "2019",
                }
            ],
            "certifications": [
                {
                    "name": "AWS Certification",
                    "issuer": None,
                    "year": None,
                    "source": "candidate",
                }
            ],
        },
        "filters": {
            "base_location": {"city": "Bengaluru", "region": None, "country": "India"},
            "work_modes": ["hybrid"],
            "target_countries": ["India"],
            "work_authorization": [],
            "licences": [],
            "salary": {
                "min": 40,
                "max": 50,
                "currency": "INR",
                "period": "year",
                "flexible": None,
                "stated_as": "40-50 LPA",
            },
            "availability_text": "60 days notice",
            "available_in_weeks": None,
            "employment_types": ["full_time"],
            "current_level": "mid",
            "target_levels": ["senior"],
            "target_titles": ["Senior Backend Engineer"],
            "industries": ["Fintech"],
            "search_context": "Wants larger ownership after a startup acquisition.",
        },
    }
    for path, value in changes.items():
        section, key = path.split("__")
        writer[section][key] = value
    return writer


def _candidate(writer: dict[str, Any] | None = None, **raw: Any) -> dict[str, Any]:
    raw_data: dict[str, Any] = {"eve_ai": {}, **raw}
    if writer is not None:
        raw_data["profile_writer"] = writer
    return {
        "id": "meter-1",
        "name": "A",
        "email": "a@example.com",
        "raw_data": raw_data,
    }


def _meter(
    candidate: dict[str, Any], prefs: dict[str, Any] | None = None
) -> dict[str, Any]:
    return calculate_profile_strength_v2(candidate, candidate["raw_data"], prefs)


# ---------------------------------------------------------------------------
# Rubric
# ---------------------------------------------------------------------------


def test_complete_profile_is_strong_and_reaches_100() -> None:
    result = _meter(_candidate(_writer()))
    assert result["scoring"] == "profile_rubric_v1"
    assert result["percent"] == 100
    assert result["label"] == "Strong"
    assert result["roles_open"] is True
    assert result["visible_to_adam"] is True
    assert result["ninety_percent_guidance"]["items"] == []


def test_weights_sum_to_100() -> None:
    assert sum(profile_meter.DIMENSION_WEIGHTS.values()) == 100


def test_same_profile_always_scores_the_same() -> None:
    candidate = _candidate(
        _writer(
            filters__salary={
                "min": None,
                "max": None,
                "currency": None,
                "period": None,
                "flexible": None,
                "stated_as": None,
            }
        )
    )
    scores = {_meter(copy.deepcopy(candidate))["percent"] for _ in range(5)}
    assert len(scores) == 1


def test_analyst_levels_no_longer_move_the_score() -> None:
    low = {
        "dimensions": [
            {"id": "target_direction", "resume_level": 0, "conversation_level": 0}
        ]
    }
    high = {
        "dimensions": [
            {"id": "target_direction", "resume_level": 4, "conversation_level": 4}
        ]
    }
    a = _meter(_candidate(_writer(), eve_ai={"analyst": low}))
    b = _meter(_candidate(_writer(), eve_ai={"analyst": high}))
    assert a["percent"] == b["percent"]


@pytest.mark.parametrize(
    ("change", "dimension"),
    [
        ({"filters__target_titles": []}, "target_direction"),
        ({"filters__availability_text": None}, "comp_logistics"),
        ({"filters__search_context": None}, "story_motivation"),
        ({"display__certifications": []}, "education_credentials"),
        ({"filters__work_modes": []}, "location_auth"),
    ],
)
def test_adding_information_never_lowers_the_score(change, dimension) -> None:
    without = _meter(_candidate(_writer(**change)))
    with_info = _meter(_candidate(_writer()))
    assert with_info["percent"] > without["percent"]
    assert (
        with_info["dimensions"][dimension]["earned_points"]
        > without["dimensions"][dimension]["earned_points"]
    )


def test_manual_edit_counts_before_the_writer_absorbs_it() -> None:
    writer = _writer(filters__target_titles=[], display__certifications=[])
    before = _meter(_candidate(writer))
    after = _meter(
        _candidate(writer, certifications=["Kubernetes CKA"]),
        prefs={"preferred_roles": ["Staff Engineer"]},
    )
    assert after["percent"] > before["percent"]


def test_uploaded_certificate_counts_as_a_credential() -> None:
    writer = _writer(display__certifications=[])
    candidate = _candidate(writer)
    without = _meter(candidate)["dimensions"]["education_credentials"]["earned_points"]
    candidate["candidate_certificates"] = [{"id": "c1", "file_name": "cert.pdf"}]
    with_upload = _meter(candidate)["dimensions"]["education_credentials"][
        "earned_points"
    ]
    assert with_upload > without


def test_foreign_target_needs_work_authorization() -> None:
    writer = _writer(filters__target_countries=["India", "Germany"])
    missing = _meter(_candidate(writer))["dimensions"]["location_auth"]
    writer["filters"]["work_authorization"] = [
        {"country": "Germany", "status": "needs_sponsorship", "detail": None}
    ]
    known = _meter(_candidate(writer))["dimensions"]["location_auth"]
    assert known["earned_points"] > missing["earned_points"]
    assert "sponsorship" in missing["gap"]


def test_fresher_is_scored_on_projects_not_jobs() -> None:
    writer = _writer(display__experience=[], filters__current_level="entry")
    candidate = _candidate(
        writer,
        projects=[
            {
                "title": "Crop yield model",
                "description": (
                    "Built a crop yield model used by 300 farmers in a pilot."
                ),
            }
        ],
    )
    result = _meter(candidate)
    assert result["is_fresher"] is True
    assert result["dimensions"]["recent_impact"]["score"] == 100


def test_empty_profile_is_building_with_gaps() -> None:
    result = _meter(_candidate(None))
    assert result["label"] == "Building"
    assert result["roles_open"] is False
    assert result["ninety_percent_guidance"]["items"]


def test_generic_profile_text_does_not_receive_full_quality_credit() -> None:
    writer = _writer(
        display__summary="I am a professional with experience and skills.",
        filters__target_titles=["professional"],
        filters__search_context="I am looking for anything.",
    )
    result = _meter(_candidate(writer, skills=["coding", "technology", "work"]))

    assert result["dimensions"]["target_direction"]["earned_points"] < 15
    assert result["dimensions"]["story_motivation"]["earned_points"] < 11


def test_duplicate_skills_do_not_create_additional_skill_credit() -> None:
    writer = _writer(display__skills=[{"name": "Python"}] * 10)
    result = _meter(_candidate(writer))

    assert result["dimensions"]["skills_depth"]["score"] < 100


@pytest.mark.parametrize(
    ("role", "minimum_score"),
    [
        ("Engineer", 6),
        ("Developer", 6),
        ("Python Developer", 9),
        ("Senior Python Backend Developer", 9),
        ("N/A", 0),
        ("Unknown", 0),
    ],
)
def test_target_role_quality_distinguishes_broad_valid_and_placeholder_roles(
    role: str, minimum_score: int
) -> None:
    writer = _writer(filters__target_titles=[role])
    result = _meter(_candidate(writer))

    assert result["dimensions"]["target_direction"]["earned_points"] >= minimum_score
    if role in {"N/A", "Unknown"}:
        assert result["dimensions"]["target_direction"]["earned_points"] < 15


@pytest.mark.parametrize("location", ["London", "Hyderabad", "Singapore", "New York"])
def test_single_and_multi_word_locations_are_valid(location: str) -> None:
    writer = _writer(filters__base_location={"city": location, "country": None})
    result = _meter(_candidate(writer))

    assert result["dimensions"]["location_auth"]["earned_points"] >= 4


@pytest.mark.parametrize("location", ["N/A", "Unknown"])
def test_placeholder_locations_do_not_receive_base_location_credit(
    location: str,
) -> None:
    writer = _writer(filters__base_location={"city": location, "country": None})
    result = _meter(_candidate(writer))

    assert result["dimensions"]["location_auth"]["earned_points"] < 12


def test_legacy_candidates_without_eve_state_keep_legacy_scoring() -> None:
    result = calculate_profile_strength_v2({"id": "x", "raw_data": {}})
    assert result.get("scoring") != "profile_rubric_v1"


def test_chat_missing_detail_is_the_highest_value_gap() -> None:
    meter = _meter(
        _candidate(_writer(filters__target_titles=[], filters__availability_text=None))
    )
    notes = eve_context.build_system_notes(writer=None, analyst=None, meter=meter)
    assert "Missing detail: the job titles or kinds of role they want next" in notes


# ---------------------------------------------------------------------------
# Certifications
# ---------------------------------------------------------------------------


def test_projection_keeps_saved_certifications_when_writer_has_others() -> None:
    import server

    candidate = _candidate(_writer(), certifications=["Kubernetes CKA"])
    candidate.update({"skills": [], "work_experience": [], "education": []})
    profile = server._normalize_for_frontend(candidate)
    keys = {certification_key(name) for name in profile["certifications"]}
    assert {"aws", "kubernetes cka"} <= keys


def test_projection_hides_certifications_the_candidate_removed() -> None:
    import server

    candidate = _candidate(
        _writer(), certifications=[], certifications_removed=["AWS Certification"]
    )
    candidate.update({"skills": [], "work_experience": [], "education": []})
    profile = server._normalize_for_frontend(candidate)
    assert profile["certifications"] == []


def test_manual_edit_tombstones_removed_writer_certification() -> None:
    raw = {"certifications": ["CKA"], "profile_writer": _writer()}
    assert certification_tombstones(raw, ["CKA"]) == ["AWS Certification"]
    # Adding it back clears the tombstone.
    raw["certifications_removed"] = ["AWS Certification"]
    assert certification_tombstones(raw, ["CKA", "AWS"]) == []


def test_runner_merge_adds_writer_certifications() -> None:
    saved, removed = eve_runner.merge_certifications(
        saved=["CKA"],
        removed=[],
        previous_writer=[],
        writer=["AWS Certification"],
        new_text="",
    )
    assert saved == ["CKA", "AWS Certification"]
    assert removed == []


def test_runner_merge_ignores_a_silent_omission_by_the_writer() -> None:
    saved, removed = eve_runner.merge_certifications(
        saved=["AWS Certification"],
        removed=[],
        previous_writer=["AWS Certification"],
        writer=[],
        new_text="I now want remote roles",
    )
    assert saved == ["AWS Certification"]
    assert removed == []


def test_runner_merge_removes_when_candidate_asks_in_chat() -> None:
    saved, removed = eve_runner.merge_certifications(
        saved=["AWS Certification", "CKA"],
        removed=[],
        previous_writer=["AWS Certification"],
        writer=[],
        new_text="Please remove the AWS certification, it expired",
    )
    assert saved == ["CKA"]
    assert removed == ["AWS Certification"]


def test_runner_does_not_restore_removed_certification_from_stale_writer() -> None:
    saved, removed = eve_runner.merge_certifications(
        saved=[], removed=["AWS DevOps intern"],
        previous_writer=["AWS DevOps intern"], writer=["AWS DevOps intern"],
        new_text="Please remove AWS DevOps intern from certifications",
    )
    assert saved == []
    assert removed == ["AWS DevOps intern"]


def test_runner_merge_respects_editor_removal_until_mentioned_again() -> None:
    kept_out, _ = eve_runner.merge_certifications(
        saved=[],
        removed=["AWS"],
        previous_writer=["AWS"],
        writer=["AWS"],
        new_text="hi",
    )
    assert kept_out == []
    back, removed = eve_runner.merge_certifications(
        saved=[],
        removed=["AWS"],
        previous_writer=[],
        writer=["AWS"],
        new_text="I renewed my AWS certification",
    )
    assert back == ["AWS"]
    assert removed == []


# ---------------------------------------------------------------------------
# Runaway chat replies
# ---------------------------------------------------------------------------


LONG = (
    "That's a really interesting move from payments into platform work, and it "
    "says a lot about how you think about reliability. I'd love to understand "
    "more about it. Platform teams value exactly that kind of judgement, and "
    "your payments background gives you a story most platform engineers do "
    "not have. Could you tell me about the kinds of roles you are "
    "considering, the level you are aiming for and which industries you would "
    "prefer?"
) * 2


def test_short_reply_passes() -> None:
    assert not eve_v3.is_too_long(
        "Nice, that's a big jump. What roles are you looking for next?"
    )


def test_long_reply_is_too_long() -> None:
    assert eve_v3.is_too_long(LONG)


def test_two_questions_are_too_long() -> None:
    assert eve_v3.is_too_long("Where are you based? Do you want remote work?")


def test_shorten_reply_keeps_sentences_in_order_and_the_last_question() -> None:
    reply = (
        "Great. Thanks for sharing that. Where are you based? "
        "What pay are you looking for?"
    )
    short = eve_v3.shorten_reply(reply)
    assert short == "Great. Thanks for sharing that. What pay are you looking for?"
    assert len(short) <= eve_v3.MAX_REPLY_CHARS


@pytest.mark.asyncio
async def test_generate_rewrites_a_long_reply(monkeypatch) -> None:
    calls: list[list[dict[str, str]]] = []

    async def fake_checked(*args, **kwargs):
        return LONG

    async def fake_complete(messages, **kwargs):
        calls.append(messages)
        return "Interesting move. What roles are you aiming for next?"

    monkeypatch.setattr(eve_v3, "_generate_checked", fake_checked)
    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    context = eve_v3.ChatContext(
        system_prompt="sys",
        history=[],
        voice_transcript="",
        known=eve_v3.KnownFacts({}),
    )
    reply = await eve_v3._generate(
        context,
        [{"role": "user", "content": "hi"}],
        latest_message="hi",
        candidate_id="c",
        session_id="s",
    )
    assert reply == "Interesting move. What roles are you aiming for next?"
    assert calls and calls[0][-1]["content"] == eve_v3.BREVITY_CORRECTION


def test_chat_prompt_is_human_with_one_line_questions() -> None:
    from app.profile import eve_prompts

    assert "Talk like a real person, not a system" in eve_prompts.CHAT_PROMPT
    assert "Match their energy and length" in eve_prompts.CHAT_PROMPT
    assert "Each question is one simple, clear line" in eve_prompts.CHAT_PROMPT
    assert "At most one question per message" in eve_prompts.CHAT_PROMPT
    # Stock openers are no longer banned outright; real reactions are fine.
    assert "never use stock openers" not in eve_prompts.CHAT_PROMPT
    assert "two short lines at most" not in eve_prompts.CHAT_PROMPT
    assert "about twelve questions" not in eve_prompts.CHAT_PROMPT


def _context() -> eve_v3.ChatContext:
    return eve_v3.ChatContext(
        system_prompt="sys",
        history=[],
        voice_transcript="",
        known=eve_v3.KnownFacts({}),
    )


@pytest.mark.asyncio
async def test_generate_keeps_the_turn_when_the_rewrite_call_fails(monkeypatch) -> None:
    async def fake_checked(*args, **kwargs):
        return LONG

    async def failing_complete(messages, **kwargs):
        raise eve_v3.HTTPException(status_code=503, detail="down")

    monkeypatch.setattr(eve_v3, "_generate_checked", fake_checked)
    monkeypatch.setattr(eve_v3, "_complete", failing_complete)
    reply = await eve_v3._generate(
        _context(),
        [{"role": "user", "content": "hi"}],
        latest_message="hi",
        candidate_id="c",
        session_id="s",
    )
    assert reply == eve_v3.shorten_reply(LONG)
    assert len(reply) < len(LONG)
    assert len(eve_v3._questions(reply)) == 1


@pytest.mark.asyncio
async def test_generate_rejects_a_rewrite_that_repeats_a_known_fact(
    monkeypatch,
) -> None:
    async def fake_checked(*args, **kwargs):
        return LONG

    async def fake_complete(messages, **kwargs):
        return "Got it. Where are you based right now?"

    monkeypatch.setattr(eve_v3, "_generate_checked", fake_checked)
    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    monkeypatch.setattr(eve_v3, "find_repeats", lambda reply, **kw: [(reply, "x")])
    reply = await eve_v3._generate(
        _context(),
        [{"role": "user", "content": "hi"}],
        latest_message="hi",
        candidate_id="c",
        session_id="s",
    )
    assert reply == eve_v3.shorten_reply(LONG)


def test_runner_merge_accepts_object_entries() -> None:
    saved, removed = eve_runner.merge_certifications(
        saved=[{"name": "CKA", "issuer": "CNCF"}],
        removed=[{"name": "PMP"}],
        previous_writer=[],
        writer=["PMP", "AWS"],
        new_text="",
    )
    assert saved == ["CKA", "AWS"]
    assert removed == ["PMP"]

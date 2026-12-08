from app.chat import service as chat_service
from app.profile.intelligence import build_unified_candidate_memory


def _profile(candidate_id, facts, memory=None):
    return {
        "id": candidate_id,
        "skills": ["Python"],
        "raw_data": {
            "narrative_facts": facts,
            "conversation_memory": memory or {"topics_explored": ["projects"]},
        },
    }


def test_cross_session_memory_contains_active_facts_and_bounded_recent_context():
    profile = _profile(
        "candidate-a",
        [{
            "fact_id": "fact-1",
            "category": "project_ownership",
            "value": "HR automation",
            "evidence": "I built HR automation",
            "source_channel": "chat",
            "verification_status": "candidate_stated",
        }],
        {"topics_explored": ["projects"], "important_corrections": []},
    )
    memory = build_unified_candidate_memory(
        profile,
        recent_messages=[
            {"role": "user", "content": str(index)} for index in range(10)
        ],
    )
    assert memory["candidate_id"] == "candidate-a"
    assert memory["narrative_facts"][0]["value"] == "HR automation"
    assert memory["conversation_memory"]["topics_explored"] == ["projects"]
    assert len(memory["recent_turns"]) == 6


def test_adam_to_eve_and_eve_to_adam_use_the_same_durable_projection():
    profile = _profile(
        "candidate-a",
        [{
            "fact_id": "fact-voice",
            "category": "professional_interests",
            "value": "distributed systems",
            "evidence": "I enjoy distributed systems",
            "source_channel": "vapi",
            "verification_status": "candidate_stated",
        }],
    )
    shared = build_unified_candidate_memory(profile)
    eve = chat_service._build_candidate_conversation_context(profile, [])
    assert eve.narrative_facts[0].source_channel == "vapi"
    assert shared["narrative_facts"] == [profile["raw_data"]["narrative_facts"][0]]


def test_corrections_remove_superseded_facts_from_both_channel_views():
    profile = _profile(
        "candidate-a",
        [
            {
                "fact_id": "old",
                "category": "career_transition",
                "value": "3 years",
                "evidence": "I have 3 years",
                "source_channel": "chat",
                "verification_status": "superseded",
            },
            {
                "fact_id": "new",
                "category": "career_transition",
                "value": "5 years",
                "evidence": "I actually have 5 years",
                "source_channel": "vapi",
                "verification_status": "candidate_stated",
            },
        ],
    )
    memory = build_unified_candidate_memory(profile)
    eve = chat_service._build_candidate_conversation_context(profile, [])
    values = [item["value"] for item in memory["narrative_facts"]]
    assert values == ["5 years"]
    assert [fact.value for fact in eve.narrative_facts] == ["5 years"]


def test_candidate_memory_projection_is_isolated_by_candidate_input():
    first = build_unified_candidate_memory(
        _profile("candidate-a", [{"category": "achievement", "value": "A"}])
    )
    second = build_unified_candidate_memory(
        _profile("candidate-b", [{"category": "achievement", "value": "B"}])
    )
    assert first["candidate_id"] == "candidate-a"
    assert second["candidate_id"] == "candidate-b"
    assert [item["value"] for item in first["narrative_facts"]] == ["A"]
    assert [item["value"] for item in second["narrative_facts"]] == ["B"]


def test_missing_memory_degrades_to_empty_projection():
    memory = build_unified_candidate_memory({"id": "candidate-a"})
    assert memory["narrative_facts"] == []
    assert memory["conversation_memory"] == {}
    assert memory["recent_turns"] == []

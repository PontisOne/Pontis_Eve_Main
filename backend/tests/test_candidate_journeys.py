from app.chat import service as chat_service
from app.chat.planner import validate_exploration_proposals
from app.profile.intelligence import build_candidate_intelligence, build_unified_candidate_memory


def _candidate(facts, *, experience_years=None, ledger=None):
    return {
        "id": "candidate-journey",
        "experience_years": experience_years,
        "skills": ["Python", "FastAPI"],
        "raw_data": {
            "narrative_facts": facts,
            "conversation_memory": {"topics_explored": ["projects"]},
        },
        "intake_ledger": ledger or [],
        "_prefs_row": {"preferred_roles": ["Backend Developer"]},
    }


def test_new_candidate_detail_gets_follow_up_and_durable_context():
    candidate = _candidate([
        {
            "fact_id": "project-1",
            "category": "project_ownership",
            "value": "HR automation project",
            "evidence": "I worked on an HR automation project using Python",
            "source_channel": "chat",
            "verification_status": "candidate_stated",
        }
    ])
    context = chat_service._build_candidate_conversation_context(
        candidate,
        [{"role": "user", "content": "I worked on an HR automation project using Python."}],
    )
    proposals, _ = validate_exploration_proposals(
        chat_service._deterministic_exploration_proposals(
            "I worked on an HR automation project using Python.", context
        ),
        context,
        latest_message="I worked on an HR automation project using Python.",
    )
    plan = chat_service._build_conversation_plan(
        latest_message="I worked on an HR automation project using Python.",
        next_topic={"field": "preferred_locations", "question": "Where?"},
        mutation={},
        exploration_proposals=proposals,
    )
    assert context.narrative_facts[0].source_channel == "chat"
    assert plan.should_ask is True
    assert plan.topic == "project_ownership_follow_up"


def test_returning_candidate_uses_durable_memory_without_replaying_old_turns():
    candidate = _candidate([
        {
            "fact_id": "voice-skill",
            "category": "professional_interests",
            "value": "distributed systems",
            "evidence": "I enjoy distributed systems",
            "source_channel": "vapi",
            "verification_status": "candidate_stated",
        }
    ], ledger=[{"topic_id": "preferred_locations", "status": "ANSWERED"}])
    context = chat_service._build_candidate_conversation_context(candidate, [])
    assert any(fact.value == "distributed systems" for fact in context.narrative_facts)
    assert context.recent_turns == []
    assert context.answered_questions == ["preferred_locations"]


def test_correction_journey_updates_current_intelligence_and_removes_old_evidence():
    candidate = _candidate([
        {
            "fact_id": "old-experience",
            "category": "career_transition",
            "value": "3 years",
            "evidence": "I have 3 years",
            "source_channel": "chat",
            "verification_status": "superseded",
        },
        {
            "fact_id": "new-experience",
            "category": "career_transition",
            "value": "5 years",
            "evidence": "I actually have 5 years",
            "source_channel": "chat",
            "verification_status": "candidate_stated",
        },
    ], experience_years=5)
    intelligence = build_candidate_intelligence(candidate)
    memory = build_unified_candidate_memory(candidate)
    assert intelligence.search_brief.experience_level.value == 5
    assert [item["value"] for item in memory["narrative_facts"]] == ["5 years"]
    assert all(item.value != "3 years" for item in intelligence.narrative_facts)


def test_matching_context_uses_active_profile_and_narrative_state_only():
    candidate = _candidate([
        {
            "fact_id": "active",
            "category": "project_ownership",
            "value": "FastAPI backend",
            "evidence": "I built a FastAPI backend",
            "source_channel": "vapi",
            "verification_status": "candidate_stated",
        },
        {
            "fact_id": "stale",
            "category": "project_ownership",
            "value": "old PHP project",
            "evidence": "old PHP project",
            "source_channel": "chat",
            "verification_status": "superseded",
        },
    ], experience_years=5)
    intelligence = build_candidate_intelligence(candidate)
    evidence_values = [item.value for item in intelligence.skills_and_expertise]
    assert "old PHP project" not in evidence_values
    assert "FastAPI backend" in [item.value for item in intelligence.narrative_facts]


def test_missing_memory_is_safe_during_a_returning_candidate_journey():
    context = chat_service._build_candidate_conversation_context(
        {"id": "candidate-journey", "raw_data": {}}, []
    )
    assert context.narrative_facts == []
    assert context.compact_memory == {}
    assert context.recent_turns == []

from app.chat import service
from app.chat.planner import (
    ExplorationProposal,
    validate_candidate_reply,
    validate_exploration_proposals,
)


def _proposal(evidence="I worked on an HR automation project using Python"):
    return {
        "topic_id": "project_ownership_follow_up",
        "category": "project_ownership",
        "reason": "The candidate volunteered a concrete project detail.",
        "evidence": evidence,
        "question_intent": "Ask what part of the project the candidate personally implemented.",
        "priority": "high",
        "optional": True,
    }


def test_volunteered_project_detail_gets_grounded_follow_up():
    context = service._build_candidate_conversation_context(
        {"raw_data": {}},
        [{"role": "user", "content": "I worked on an HR automation project using Python."}],
    )
    proposals, dropped = validate_exploration_proposals(
        [_proposal()], context, latest_message="I worked on an HR automation project using Python."
    )
    assert not dropped
    assert proposals[0].category == "project_ownership"


def test_plan_prefers_one_exploration_follow_up_over_profile_question():
    proposal = service._build_conversation_plan(
        latest_message="I worked on an HR automation project using Python.",
        next_topic={"field": "preferred_locations", "question": "Where?"},
        mutation={},
        exploration_proposals=[ExplorationProposal.model_validate(_proposal())],
    )
    # The production parser returns ExplorationProposal objects; this assertion
    # uses that public validation path to keep the test independent of storage.
    assert proposal.action == "explore_new_topic"
    assert proposal.topic == "project_ownership_follow_up"
    assert proposal.should_ask is True


def test_recent_asked_and_skipped_topics_are_suppressed():
    context = service._build_candidate_conversation_context(
        {
            "raw_data": {},
            "intake_ledger": [
                {"topic_id": "project_ownership_follow_up", "status": "SKIPPED"},
                {"topic_id": "technical_challenge_follow_up", "status": "ASKED"},
            ],
        },
        [{"role": "assistant", "content": "What part did you personally implement?"}],
    )
    proposals, dropped = validate_exploration_proposals(
        [_proposal(), {**_proposal(), "topic_id": "technical_challenge_follow_up"}],
        context,
        latest_message="I worked on an HR automation project using Python.",
    )
    assert proposals == []
    assert len(dropped) == 2


def test_direct_question_acknowledgement_and_refusal_do_not_trigger_follow_up():
    proposal = []
    for message in ("Can you explain what Redis is?", "Okay.", "I don't want to discuss my previous company."):
        plan = service._build_conversation_plan(
            latest_message=message,
            next_topic={"field": "skills", "question": "What skills?"},
            mutation={},
            exploration_proposals=proposal,
        )
        assert plan.should_ask is False
    assert service._build_conversation_plan(
        latest_message="Can you explain what Redis is?",
        next_topic={"field": "skills", "question": "What skills?"},
        mutation={},
        exploration_proposals=[],
    ).action == "answer_candidate_query"


def test_embedded_missing_information_question_is_direct_and_not_a_field_answer():
    message = "I said which info of me is missing"
    plan = service._build_conversation_plan(
        latest_message=message,
        next_topic={"field": "certifications", "question": "Any certifications?"},
        mutation={},
        exploration_proposals=[],
    )
    assert plan.action == "answer_candidate_query"
    assert plan.should_ask is False
    assert service._deterministic_chat_field_fallback(message, "certifications") == {}


def test_profile_missing_questions_are_direct_conversation_intent():
    for message in (
        "what else do you need",
        "i just want you to ask me any missing details in my profile",
    ):
        plan = service._build_conversation_plan(
            latest_message=message,
            next_topic=None,
            mutation={},
            exploration_proposals=[],
        )
        assert plan.action == "answer_candidate_query"
        assert plan.should_ask is False


def test_completion_statement_is_answered_from_profile_context():
    plan = service._build_conversation_plan(
        latest_message="I guess I have covered everything.",
        next_topic={"field": "remote_preference", "question": "Remote or hybrid?"},
        mutation={},
        exploration_proposals=[],
    )
    assert plan.action == "answer_candidate_query"
    assert plan.should_ask is False


def test_empty_template_asks_for_a_profile_field_not_a_generic_handoff():
    assert service._chat_template_reply({}, None) == (
        "Which profile field would you like to edit or work on next?"
    )


def test_partially_known_experience_does_not_create_redundant_follow_up():
    context = service._build_candidate_conversation_context(
        {"experience_years": 3, "raw_data": {}}, []
    )
    assert service._deterministic_exploration_proposals(
        "I have 3 years of experience.", context
    ) == []


def test_invalid_exploration_payload_falls_back_to_deterministic_evidence():
    context = service._build_candidate_conversation_context(
        {"raw_data": {}},
        [{"role": "user", "content": "I used FastAPI to build the backend."}],
    )
    assert service._deterministic_exploration_proposals(
        "I used FastAPI to build the backend.", context
    )[0]["evidence"] == "used FastAPI"


def test_reply_validation_keeps_follow_up_to_one_grounded_question():
    context = service._build_candidate_conversation_context({"raw_data": {}}, [])
    plan = service.ConversationPlan(action="ask_follow_up", topic="project", should_ask=True)
    assert validate_candidate_reply("What did you personally implement?", plan, context) is None
    assert validate_candidate_reply("What did you implement? And what was hard?", plan, context)


def test_chat_extraction_unwraps_singleton_scalar_arrays():
    _, extracted = service._parse_chat_extraction(
        '{"updates":{"expected_salary":["7lpa"]},"remove":{}}'
    )
    assert extracted["updates"] == {"expected_salary": "7lpa"}


def test_acknowledgement_reply_can_contain_one_natural_question():
    context = service._build_candidate_conversation_context({"raw_data": {}}, [])
    plan = service.ConversationPlan(
        action="acknowledge_and_continue", should_ask=False
    )
    assert validate_candidate_reply("Thanks, I saved that. What would you like to explore?", plan, context) is None

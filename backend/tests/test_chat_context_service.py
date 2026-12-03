from app.services.chat_context_service import (
    _authoritative_chat_topic,
    _replace_generic_profile_update_reply,
    _route_authoritative_chat_answer,
    _sanitize_profile_completion_claim,
    _validate_chat_profile_updates,
    _validate_profile_question_reply,
)


def test_authoritative_topic_binds_to_latest_assistant_question():
    history = [
        {"role": "assistant", "content": "What skills do you have?"},
        {"role": "user", "content": "Python and SQL"},
    ]
    assert _authoritative_chat_topic(history) == "skills"


def test_authoritative_answer_routes_certifications_without_role_contamination():
    assert _route_authoritative_chat_answer("certifications", "AWS, PMP") == {
        "certifications": ["AWS", "PMP"]
    }


def test_profile_update_validation_reports_missing_required_fields():
    updates, problems = _validate_chat_profile_updates(
        {"education": [{"degree": "B.Tech"}]}
    )
    assert updates is None
    assert problems == ["For education, please include the institution."]


def test_response_processing_sanitizes_inaccurate_completion_claim():
    result = _sanitize_profile_completion_claim(
        "Your profile is fully complete.",
        {
            "percent": 62,
            "ninety_percent_guidance": {"items": [{"action": "add projects"}]},
        },
    )
    assert "62%" in result
    assert "fully complete" not in result


def test_response_processing_replaces_empty_profile_heading():
    assert "saving" in _replace_generic_profile_update_reply(
        "Here is the updated profile.", {"skills": ["Python"]}
    )


def test_ineligible_profile_questions_are_removed():
    result = _validate_profile_question_reply(
        "What is your education?", [{"topic_id": "skills", "question": "What skills?"}]
    )
    assert "education" not in result.lower()

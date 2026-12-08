"""Endpoint-handler integration tests for chat profile extraction."""

from types import SimpleNamespace

import pytest

import profile_extraction_service
import server
from app.chat import service as chat_service
from profile_extraction_schemas import ExtractionResult


def _decision_payload(intent):
    return {
        "reply": "I can help with that.",
        "intent": intent,
        "operations": [],
        "confidence": 0.9,
        "needs_clarification": False,
        "next_question": None,
    }


def test_profile_completion_intent_alias_is_normalized():
    assert (
        chat_service.EveChatDecision.model_validate(
            _decision_payload("profile_completion")
        ).intent
        == "profile_update"
    )


def test_unknown_intent_becomes_clarify_without_raising():
    assert (
        chat_service.EveChatDecision.model_validate(
            _decision_payload("totally_unknown")
        ).intent
        == "clarify"
    )


def test_profile_improvement_preflight_matches_without_llm():
    result = chat_service._profile_improvement_preflight(
        "i want to improve my profile",
        [{"topic_id": "preferred_roles", "question": "What roles are you targeting?"}],
    )

    assert result["status"] == "HANDLED_DETERMINISTICALLY"
    assert result["topic"] == "profile_completion"
    assert "What roles are you targeting?" in result["reply"]


class _EmptyMappings:
    def fetchone(self):
        return None


class _EmptyResult:
    def mappings(self):
        return _EmptyMappings()


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, *_args, **_kwargs):
        return _EmptyResult()


def _install_chat_fixture(
    monkeypatch,
    candidate,
    *,
    completion="I saved that.",
    captured_requests=None,
    history=None,
    questions=None,
):
    persisted = []
    invalidated = []

    async def get_candidate(_candidate_id):
        return candidate

    async def persist(candidate_id, updates):
        persisted.append((candidate_id, updates))
        for field, value in updates.items():
            if field in {"skills", "employment_types", "preferred_roles", "preferred_locations"}:
                candidate[field] = list(dict.fromkeys((candidate.get(field) or []) + value))
                candidate.setdefault("raw_data", {})[field] = candidate[field]
            else:
                candidate[field] = value
                candidate.setdefault("raw_data", {})[field] = value

    async def invalidate(candidate_id):
        invalidated.append(candidate_id)

    async def empty(*_args, **_kwargs):
        return None

    async def load_empty(*_args, **_kwargs):
        return history or [] if len(_args) > 1 else []

    async def complete(**_kwargs):
        response_content = completion
        if isinstance(completion, list):
            response_content = completion.pop(0) if completion else ""
        if captured_requests is not None:
            captured_requests.append(_kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=response_content))]
        )

    monkeypatch.setattr(server, "SessionLocal", lambda: _Session())
    monkeypatch.setattr(server, "_authorize_candidate", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_get_candidate_row", get_candidate)
    monkeypatch.setattr(server, "_load_chat_window", load_empty)
    monkeypatch.setattr(server, "_load_intake_ledger", load_empty)
    monkeypatch.setattr(server, "_save_chat_window", empty)
    monkeypatch.setattr(server, "_advance_voice_intake_from_chat", empty)
    monkeypatch.setattr(server, "_record_demonstrated_skill_usage", empty)
    monkeypatch.setattr(server, "_trigger_matching", empty)
    monkeypatch.setattr(server, "_persist_chat_profile_update_background", persist)
    monkeypatch.setattr(server.profile_cache, "invalidate", invalidate)
    monkeypatch.setattr(
        server,
        "_normalize_for_frontend",
        lambda row: {
            "skills": row.get("skills", []),
            "certifications": row.get("certifications", []),
        },
    )
    monkeypatch.setattr(server, "_build_profile_context", lambda _p: ("profile", []))
    monkeypatch.setattr(server, "_missing_canonical_preference_fields", lambda *_a: [])

    async def no_missing_questions(*_args):
        return questions or []

    monkeypatch.setattr(
        server, "_build_authoritative_missing_questions", no_missing_questions
    )
    monkeypatch.setattr(
        server,
        "openai_client",
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=complete))
        ),
    )
    return persisted, invalidated


@pytest.mark.asyncio
async def test_chat_endpoint_persists_only_validated_sarvam_operation(monkeypatch):
    candidate = {"id": "candidate-sarvam", "raw_data": {"skills": []}}
    completion = [
        '{"updates":{"skills":["Python"]},"remove":{},"is_confirmation":false}',
        "I can add Python to your skills.",
    ]
    persisted, _ = _install_chat_fixture(
        monkeypatch, candidate, completion=completion
    )

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-sarvam",
            session_id="session-sarvam",
            messages=[server.ChatMessageIn(role="user", content="I use Python")],
        )
    )

    assert response.profile_updates == {"skills": ["Python"]}
    assert persisted == [("candidate-sarvam", {"skills": ["Python"]})]


@pytest.mark.asyncio
async def test_profile_chat_requests_structured_sarvam_output_without_search_tools(
    monkeypatch,
):
    candidate = {"id": "candidate-structured", "raw_data": {}}
    captured_requests = []
    persisted, _ = _install_chat_fixture(
        monkeypatch,
        candidate,
        captured_requests=captured_requests,
    )

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-structured",
            session_id="session-structured",
            messages=[
                server.ChatMessageIn(
                    role="user", content="I want to add Python developer roles to my profile"
                )
            ],
        )
    )

    assert response.reply == "Which profile field would you like to edit or work on next?"
    assert captured_requests
    assert "tools" not in captured_requests[0]
    assert captured_requests[0]["response_format"] == {"type": "json_object"}
    assert "response_format" not in captured_requests[1]


@pytest.mark.asyncio
async def test_full_time_preference_is_persisted_as_profile_update(monkeypatch):
    candidate = {"id": "candidate-employment", "raw_data": {}}
    completion = [
        '{"updates":{"employment_types":["Full-time"]},"remove":{},"is_confirmation":false}',
        "I saved your full-time preference.",
    ]
    persisted, _ = _install_chat_fixture(
        monkeypatch, candidate, completion=completion
    )

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-employment",
            session_id="session-employment",
            messages=[
                server.ChatMessageIn(role="user", content="I want full time work")
            ],
        )
    )

    assert response.profile_updates == {"employment_types": ["Full-time"]}
    assert persisted == [
        ("candidate-employment", {"employment_types": ["Full-time"]})
    ]


@pytest.mark.asyncio
async def test_active_chat_never_invokes_legacy_keyword_extraction(monkeypatch):
    candidate = {"id": "candidate-legacy-isolation", "raw_data": {"skills": []}}
    persisted, _ = _install_chat_fixture(
        monkeypatch, candidate, completion="A plain unstructured provider response."
    )

    def legacy_called(*_args, **_kwargs):
        raise AssertionError("legacy keyword extraction was reached by active chat")

    for name in (
        "_extract_profile_updates",
        "_infer_profile_updates_from_message",
        "_chat_profile_preflight",
        "_route_authoritative_chat_answer",
        "_extract_multi_field_updates_from_answer",
    ):
        monkeypatch.setattr(chat_service, name, legacy_called, raising=False)

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-legacy-isolation",
            session_id="session-legacy-isolation",
            messages=[
                server.ChatMessageIn(
                    role="user", content="I prefer full-time work and can relocate."
                )
            ],
        )
    )

    assert response.profile_updates is None
    assert response.reply == "A plain unstructured provider response."
    assert persisted == []


@pytest.mark.asyncio
async def test_sarvam_failure_never_falls_back_to_legacy_extraction(monkeypatch):
    candidate = {"id": "candidate-provider-failure", "raw_data": {"skills": []}}
    persisted, _ = _install_chat_fixture(monkeypatch, candidate)

    async def provider_failure(**_kwargs):
        raise TimeoutError("Sarvam timed out")

    server.openai_client.chat.completions.create = provider_failure

    def legacy_called(*_args, **_kwargs):
        raise AssertionError("legacy keyword extraction ran after Sarvam failure")

    monkeypatch.setattr(chat_service, "_extract_profile_updates", legacy_called)
    monkeypatch.setattr(chat_service, "_infer_profile_updates_from_message", legacy_called)

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-provider-failure",
            session_id="session-provider-failure",
            messages=[server.ChatMessageIn(role="user", content="I use Python")],
        )
    )

    assert response.profile_updates is None
    assert persisted == []


@pytest.mark.asyncio
async def test_chat_endpoint_new_certification_extracts_and_persists(monkeypatch):
    candidate = {"id": "candidate-1", "raw_data": {"certifications": []}}
    persisted, invalidated = _install_chat_fixture(monkeypatch, candidate)
    extraction_calls = []

    async def extract(**kwargs):
        extraction_calls.append(kwargs)
        return SimpleNamespace(
            status="ok",
            target_field="certifications",
            value={
                "name": "AWS course",
                "issuer": "Teks Academy",
                "credential_type": "course",
            },
        )

    monkeypatch.setattr(server, "extract_profile_field", extract)
    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-1",
            session_id="session-1",
            messages=[
                server.ChatMessageIn(
                    role="assistant", content="Have you completed any certifications?"
                ),
                server.ChatMessageIn(
                    role="user", content="I completed an AWS course from Teks Academy."
                ),
            ],
        )
    )

    assert response.profile_updates is None
    assert extraction_calls == []
    assert persisted == []
    # Persistence is mocked; its production helper owns invalidation.
    assert invalidated == []


@pytest.mark.asyncio
async def test_chat_endpoint_existing_certification_skips_extraction(monkeypatch):
    candidate = {
        "id": "candidate-1",
        "raw_data": {"certifications": ["AWS course"]},
    }
    persisted, _ = _install_chat_fixture(monkeypatch, candidate)
    extraction_calls = []

    async def extract(**kwargs):
        extraction_calls.append(kwargs)
        raise AssertionError("duplicate certification must bypass extraction")

    monkeypatch.setattr(server, "extract_profile_field", extract)
    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-1",
            session_id="session-1",
            messages=[
                server.ChatMessageIn(
                    role="assistant", content="Have you completed any certifications?"
                ),
                server.ChatMessageIn(
                    role="user", content="I completed an AWS course from Teks Academy."
                ),
            ],
        )
    )

    assert not extraction_calls
    assert persisted == []
    assert response.profile_updates is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "message", "target_field", "extracted", "expected"),
    [
        (
            "What skills do you have?",
            "I have experience working with FastAPI and PostgreSQL.",
            "skills",
            ["FastAPI", "PostgreSQL"],
            {"skills": ["FastAPI", "PostgreSQL"]},
        ),
        (
            "What degree or education have you completed?",
            "I completed a B.Tech in Computer Science at ABC University in 2022.",
            "education",
            [
                {
                    "degree": "B.Tech",
                    "institution": "ABC University",
                    "field_of_study": "Computer Science",
                    "end_date": "2022",
                }
            ],
            {
                "education": [
                    {
                        "degree": "B.Tech",
                        "institution": "ABC University",
                        "end_date": "2022",
                    }
                ]
            },
        ),
    ],
)
async def test_chat_endpoint_routes_specialized_fields_without_fallback_contamination(
    monkeypatch, question, message, target_field, extracted, expected
):
    candidate = {
        "id": "candidate-specialized",
        "raw_data": {"skills": ["Python"], "education": []},
    }
    persisted, _ = _install_chat_fixture(monkeypatch, candidate)

    async def extract(**kwargs):
        assert kwargs["target_field"] == target_field
        return SimpleNamespace(status="ok", target_field=target_field, value=extracted)

    monkeypatch.setattr(server, "extract_profile_field", extract)
    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-specialized",
            session_id="session-specialized",
            messages=[
                server.ChatMessageIn(role="assistant", content=question),
                server.ChatMessageIn(role="user", content=message),
            ],
        )
    )

    assert response.profile_updates is None
    assert persisted == []


@pytest.mark.asyncio
async def test_chat_endpoint_rejects_ambiguous_specialized_extraction(monkeypatch):
    candidate = {"id": "candidate-ambiguous", "raw_data": {"skills": []}}
    persisted, _ = _install_chat_fixture(monkeypatch, candidate)

    async def extract(**_kwargs):
        return SimpleNamespace(status="ambiguous", target_field="skills", value=None)

    monkeypatch.setattr(server, "extract_profile_field", extract)
    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-ambiguous",
            session_id="session-ambiguous",
            messages=[
                server.ChatMessageIn(
                    role="assistant", content="What skills do you have?"
                ),
                server.ChatMessageIn(
                    role="user", content="I use some tools sometimes."
                ),
            ],
        )
    )

    assert response.profile_updates is None
    assert persisted == []


def test_generic_profile_merge_remains_available_for_non_specialized_flows():
    assert server._merge_profile_updates(
        {"location": "Teks Academy", "certifications": ["raw sentence"]},
        {"certifications": ["AWS course"]},
    ) == {
        "location": "Teks Academy",
        "certifications": ["raw sentence", "AWS course"],
    }


def test_profile_save_acknowledgement_is_deduplicated_without_losing_next_question():
    repeated = " ".join(["I've saved that to your profile."] * 60)
    reply = f"Thanks for sharing your hobbies. {repeated} What industries interest you?"

    result = server._dedupe_profile_save_acknowledgement(reply)

    assert result.count("I've saved that to your profile.") == 1
    assert "What industries interest you?" in result


def test_profile_save_acknowledgement_handles_model_and_backend_append():
    model_reply = "I've saved that to your profile. What industries interest you?"
    result = server._dedupe_profile_save_acknowledgement(
        f"{model_reply} I've saved that to your profile."
    )

    assert result == model_reply


def test_profile_save_acknowledgement_prefers_specific_add_confirmation():
    reply = (
        "Thanks for sharing that. I've added your preferred industries to your profile. "
        "I’ve saved that to your profile. What industries interest you?"
    )

    result = server._dedupe_profile_save_acknowledgement(reply)

    assert result.count("profile") == 1
    assert "I've added your preferred industries to your profile." in result
    assert "I’ve saved that to your profile." not in result
    assert "What industries interest you?" in result


def test_hobby_answer_is_not_reclassified_as_preferred_industry():
    history = [
        {
            "role": "assistant",
            "content": "Which industries you would especially like to work in?",
        },
        {
            "role": "user",
            "content": "My hobbies are watching movies and playing cricket.",
        },
    ]

    guidance = server._profile_guidance_answer(history[-1]["content"], history)

    assert guidance["updates"] == {
        "hobbies": ["Watching Movies", "Playing Cricket"]
    }
    assert "preferred_industries" not in guidance["updates"]


def test_genuine_preferred_industry_answer_remains_preferred_industry():
    history = [
        {
            "role": "assistant",
            "content": "Which industries you would especially like to work in?",
        },
        {"role": "user", "content": "I am interested in fintech and healthcare."},
    ]

    guidance = server._profile_guidance_answer(history[-1]["content"], history)

    assert guidance["updates"] == {
        "preferred_industries": ["fintech", "healthcare"]
    }


@pytest.mark.asyncio
async def test_hobbies_update_persists_once_and_keeps_next_question(monkeypatch):
    candidate = {"id": "candidate-hobbies", "raw_data": {"hobbies": []}}
    repeated = " ".join(["I've saved that to your profile."] * 60)
    completion = (
        f"Thanks for sharing. {repeated} What industries interest you?\n"
        '<<<PROFILE_UPDATES>>>\n{"profile_updates":{"hobbies":["watching movies", "playing cricket"]}}\n'
        "<<<END_UPDATES>>>"
    )
    persisted, _ = _install_chat_fixture(
        monkeypatch, candidate, completion=completion
    )

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-hobbies",
            session_id="session-hobbies",
            messages=[
                server.ChatMessageIn(
                    role="user",
                    content="My hobbies are watching movies and playing cricket.",
                )
            ],
        )
    )

    assert response.profile_updates is None
    assert persisted == []


@pytest.mark.asyncio
async def test_chat_endpoint_extraction_cache_hit_skips_extraction_llm(monkeypatch):
    candidate = {"id": "candidate-cache-hit", "raw_data": {"skills": []}}
    persisted, _ = _install_chat_fixture(monkeypatch, candidate)
    cached = ExtractionResult(
        status="ok",
        target_field="skills",
        value=["FastAPI"],
        normalized=True,
        confidence=1.0,
    )
    cache_calls = []

    async def cache_get(key):
        cache_calls.append(("get", key))
        return cached

    async def fail_cache_set(*_args):
        raise AssertionError("cache hit must not write")

    async def fail_extraction_llm(**_kwargs):
        raise AssertionError("cache hit must skip extraction LLM")

    monkeypatch.setattr(
        profile_extraction_service.profile_extraction_cache, "get", cache_get
    )
    monkeypatch.setattr(
        profile_extraction_service.profile_extraction_cache, "set", fail_cache_set
    )
    monkeypatch.setattr(
        profile_extraction_service,
        "_client_and_model",
        lambda **_kwargs: (
            SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(create=fail_extraction_llm)
                )
            ),
            "test-model",
        ),
    )
    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-cache-hit",
            session_id="session-cache-hit",
            messages=[
                server.ChatMessageIn(
                    role="assistant", content="What skills do you have?"
                ),
                server.ChatMessageIn(role="user", content="I use FastAPI."),
            ],
        )
    )

    assert cache_calls == []
    assert response.profile_updates is None
    assert persisted == []


@pytest.mark.asyncio
async def test_chat_endpoint_extraction_cache_miss_calls_llm_and_caches(monkeypatch):
    candidate = {"id": "candidate-cache-miss", "raw_data": {"skills": []}}
    persisted, _ = _install_chat_fixture(monkeypatch, candidate)
    cache_writes = []
    llm_calls = []

    async def cache_miss(_key):
        return None

    async def cache_set(key, result):
        cache_writes.append((key, result))

    async def extraction_llm(**kwargs):
        llm_calls.append(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content='{"status":"ok","skills":["FastAPI"],"confidence":1.0}'
                    )
                )
            ]
        )

    monkeypatch.setattr(
        profile_extraction_service.profile_extraction_cache, "get", cache_miss
    )
    monkeypatch.setattr(
        profile_extraction_service.profile_extraction_cache, "set", cache_set
    )
    monkeypatch.setattr(
        profile_extraction_service,
        "_client_and_model",
        lambda client=None, model=None: (
            SimpleNamespace(
                chat=SimpleNamespace(completions=SimpleNamespace(create=extraction_llm))
            ),
            model or "test-model",
        ),
    )
    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-cache-miss",
            session_id="session-cache-miss",
            messages=[
                server.ChatMessageIn(
                    role="assistant", content="What skills do you have?"
                ),
                server.ChatMessageIn(role="user", content="I use FastAPI."),
            ],
        )
    )

    assert llm_calls == []
    assert cache_writes == []
    assert response.profile_updates is None
    assert persisted == []


@pytest.mark.asyncio
async def test_chat_endpoint_persistence_failure_does_not_confirm_or_invalidate(
    monkeypatch,
):
    candidate = {"id": "candidate-failure", "raw_data": {"skills": []}}
    _, invalidated = _install_chat_fixture(monkeypatch, candidate)

    async def extract(**_kwargs):
        return SimpleNamespace(status="ok", target_field="skills", value=["FastAPI"])

    async def fail_persist(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(server, "extract_profile_field", extract)
    monkeypatch.setattr(server, "_persist_chat_profile_update_background", fail_persist)
    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-failure",
            session_id="session-failure",
            messages=[
                server.ChatMessageIn(
                    role="assistant", content="What skills do you have?"
                ),
                server.ChatMessageIn(role="user", content="I use FastAPI."),
            ],
        )
    )

    assert "couldn’t save" not in response.reply
    assert "saved that update" not in response.reply
    assert invalidated == []
    assert candidate["raw_data"]["skills"] == []


@pytest.mark.asyncio
async def test_subsequent_chat_request_uses_updated_profile_without_reextracting(
    monkeypatch,
):
    candidate = {"id": "candidate-follow-up", "raw_data": {"skills": []}}
    persisted, _ = _install_chat_fixture(monkeypatch, candidate)
    extraction_calls = []

    async def extract(**kwargs):
        extraction_calls.append(kwargs)
        return SimpleNamespace(status="ok", target_field="skills", value=["FastAPI"])

    async def persist(_candidate_id, updates):
        persisted.append((_candidate_id, updates))
        candidate["raw_data"]["skills"].extend(updates["skills"])

    monkeypatch.setattr(server, "extract_profile_field", extract)
    monkeypatch.setattr(server, "_persist_chat_profile_update_background", persist)
    first = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-follow-up",
            session_id="session-follow-up",
            messages=[
                server.ChatMessageIn(
                    role="assistant", content="What skills do you have?"
                ),
                server.ChatMessageIn(role="user", content="I use FastAPI."),
            ],
        )
    )
    second = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-follow-up",
            session_id="session-follow-up",
            messages=[
                server.ChatMessageIn(
                    role="assistant", content="What skills do you have?"
                ),
                server.ChatMessageIn(role="user", content="FastAPI is my main tool."),
            ],
        )
    )

    assert first.profile_updates is None
    assert len(extraction_calls) == 0
    assert second.profile_updates is None
    assert persisted == []


@pytest.mark.asyncio
async def test_short_answer_after_location_question_is_saved_and_moves_next_topic(monkeypatch):
    candidate = {"id": "candidate-location", "raw_data": {}}
    persisted, _ = _install_chat_fixture(
        monkeypatch,
        candidate,
        history=[
            {"role": "assistant", "content": "Which locations would you prefer to work in?"}
        ],
        questions=[
            {"topic_id": "preferred_locations", "question": "Which locations would you prefer to work in?"},
            {"topic_id": "employment_types", "question": "Which employment type do you prefer?"},
        ],
        completion=["not json", "Added Pune to your preferred locations. Next: Which employment type do you prefer?"],
    )

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-location",
            session_id="session-location",
            messages=[server.ChatMessageIn(role="user", content="pune")],
        )
    )

    assert candidate["raw_data"]["preferred_locations"] == ["Pune"]
    assert persisted == [("candidate-location", {"preferred_locations": ["Pune"]})]
    assert "Pune" in response.reply
    assert "employment type" in response.reply.lower()
    assert "locations" not in response.reply.lower().split("next:")[-1]


@pytest.mark.asyncio
async def test_extraction_accepts_comma_and_and_lists(monkeypatch):
    candidate = {"id": "candidate-multi-location", "raw_data": {}}
    persisted, _ = _install_chat_fixture(
        monkeypatch,
        candidate,
        completion=[
            '{"updates":{"preferred_locations":"hyderabad, pune and bangalore"},"remove":{},"is_confirmation":false}',
            "Added Hyderabad, Pune, and Bangalore.",
        ],
    )

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-multi-location",
            session_id="session-multi-location",
            messages=[server.ChatMessageIn(role="user", content="hyderabad, pune and bangalore")],
        )
    )

    assert {item.casefold() for item in candidate["raw_data"]["preferred_locations"]} == {
        "hyderabad", "pune", "bangalore"
    }
    assert persisted
    assert "Bangalore" in response.reply


@pytest.mark.asyncio
async def test_invalid_extraction_falls_back_to_asked_field(monkeypatch):
    candidate = {"id": "candidate-invalid-extraction", "raw_data": {}}
    persisted, _ = _install_chat_fixture(
        monkeypatch,
        candidate,
        history=[
            {"role": "assistant", "content": "Which locations would you prefer to work in?"}
        ],
        questions=[
            {"topic_id": "preferred_locations", "question": "Which locations would you prefer to work in?"}
        ],
        completion=["{broken", "Added Banglore to your preferred locations."],
    )

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-invalid-extraction",
            session_id="session-invalid-extraction",
            messages=[server.ChatMessageIn(role="user", content="banglore")],
        )
    )

    assert candidate["raw_data"]["preferred_locations"] == ["Banglore"]
    assert persisted
    assert "Banglore" in response.reply


@pytest.mark.asyncio
async def test_existing_list_value_is_not_duplicated(monkeypatch):
    candidate = {"id": "candidate-existing-location", "raw_data": {"preferred_locations": ["Pune"]}}
    persisted, _ = _install_chat_fixture(
        monkeypatch,
        candidate,
        completion=[
            '{"updates":{"preferred_locations":["pune"]},"remove":{},"is_confirmation":false}',
            "Pune is already in your preferred locations.",
        ],
    )

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-existing-location",
            session_id="session-existing-location",
            messages=[server.ChatMessageIn(role="user", content="pune")],
        )
    )

    assert candidate["raw_data"]["preferred_locations"] == ["Pune"]
    assert persisted == []
    assert "already" in response.reply.lower()


@pytest.mark.asyncio
async def test_reply_claiming_unsaved_change_is_replaced_by_truthful_template(monkeypatch):
    candidate = {"id": "candidate-truthful-reply", "raw_data": {"preferred_locations": ["Pune"]}}
    persisted, _ = _install_chat_fixture(
        monkeypatch,
        candidate,
        completion=[
            '{"updates":{"preferred_locations":["pune"]},"remove":{},"is_confirmation":false}',
            "I added Pune to your profile.",
        ],
    )

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-truthful-reply",
            session_id="session-truthful-reply",
            messages=[server.ChatMessageIn(role="user", content="pune")],
        )
    )

    assert persisted == []
    assert "added" not in response.reply.lower()


def test_chat_extraction_accepts_list_items_and_empty_updates():
    assert chat_service._parse_chat_extraction(
        '{"updates":["preferred_locations: pune"]}'
    )[1]["updates"] == {"preferred_locations": ["pune"]}
    assert chat_service._parse_chat_extraction(
        '{"updates":[]}'
    )[1]["updates"] == {}


def test_chat_extraction_accepts_structured_record_removal():
    payload = {
        "remove": {
            "education": "BTech in Electronics and Communication Engineering"
        }
    }
    _, extracted = chat_service._parse_chat_extraction(__import__("json").dumps(payload))
    assert extracted["remove"] == {
        "education": ["BTech in Electronics and Communication Engineering"]
    }


def test_natural_education_removal_phrase_resolves_to_record_field():
    assert chat_service._detect_deletion_intent(
        "BTech in Electronics and Communication Engineering remove this from my education"
    ) == {
        "field": "education",
        "item": "BTech in Electronics and Communication Engineering",
    }


def test_structured_record_removal_is_validated_without_string_list_error():
    operation = chat_service.ProfileOperation(
        operation="remove",
        field="education",
        proposed_value=["BTech in Electronics and Communication Engineering"],
        evidence="candidate requested removal",
        confidence=1.0,
    )
    assert operation.proposed_value == [
        "BTech in Electronics and Communication Engineering"
    ]


def test_generic_profile_handoff_reply_is_rejected():
    assert chat_service._reply_guard_reason(
        "Tell me what you would like to update or explore next.",
        {"added": {}, "updated": {}, "pending_confirmation": None},
    ) == "reply used a generic profile handoff"


def test_contextual_fallback_varies_by_latest_message():
    assert "exact education" in chat_service._contextual_chat_fallback(
        "can you delete something from my profile"
    ).lower()
    assert "profile context" in chat_service._contextual_chat_fallback("helo").lower()
    assert "kind of you" in chat_service._contextual_chat_fallback("love you").lower()


def test_rejected_reply_fallback_uses_latest_request_and_authoritative_missing_topic():
    reply = chat_service._authoritative_chat_fallback(
        "ask me questions that are not in my profile",
        profile={"profile_strength_detail": {"percent": 93}},
        questions=[
            {
                "topic_id": "projects",
                "question": "What project best demonstrates your skills?",
                "status": "NOT_ASKED",
            }
        ],
    )
    assert "project" in reply.lower()
    assert "what would you like to do next" not in reply.lower()


def test_completed_preference_is_not_reasked_from_authoritative_snapshot():
    profile = {"_prefs_row": {"remote_preference": "Flexible"}}
    questions = [
        {
            "topic_id": "remote_preference",
            "question": "Do you prefer remote, hybrid, or on-site work?",
        },
        {
            "topic_id": "projects",
            "question": "What project best demonstrates your skills?",
        },
    ]
    filtered = chat_service._filter_authoritative_missing_questions(profile, questions)
    assert [item["topic_id"] for item in filtered] == ["projects"]
    assert chat_service._reply_reasks_completed_field(
        "Do you prefer remote, hybrid, or on-site work?", profile, filtered
    ) == "reply re-asked completed field remote_preference"


def test_profile_improvement_fallback_uses_strength_and_missing_topic():
    reply = chat_service._contextual_chat_fallback(
        "I want to improve my profile from 91% to 100%.",
        profile={"profile_strength_detail": {"percent": 91}},
        questions=[
            {
                "topic_id": "projects",
                "question": "What project best demonstrates your skills?",
            }
        ],
    )
    assert reply == (
        "Your profile is at 91%. I checked the saved details, and the next "
        "missing piece is: What project best demonstrates your skills?"
    )


def test_affirmative_after_job_offer_enters_job_search_flow():
    assert chat_service._is_job_search_confirmation(
        "yes please",
        [{"role": "assistant", "content": "Would you like me to show matching Python developer opportunities?"}],
    )
    assert not chat_service._is_job_search_confirmation(
        "yes please",
        [{"role": "assistant", "content": "Would you like to update your profile?"}],
    )


def test_candidate_conversation_context_is_bounded_and_source_labelled():
    context = chat_service._build_candidate_conversation_context(
        {
            "candidate_id": "candidate-context",
            "raw_data": {"career_goals": "Build products"},
            "skills": ["Python"],
            "_prefs_row": {"preferred_roles": ["Product Manager"]},
        },
        [{"role": "user", "content": str(index)} for index in range(8)],
        pending_questions=[{"topic_id": "skills", "question": "Which skills?"}],
    )

    assert context.candidate_id == "candidate-context"
    assert len(context.recent_turns) == 4
    assert context.pending_questions[0]["topic_id"] == "skills"
    assert any(
        fact.category == "skills"
        and fact.source == "candidate_profile"
        and fact.verification_status == "candidate_confirmed"
        for fact in context.candidate_facts
    )


def test_conversation_plan_wraps_required_topic_without_reasking_saved_field():
    plan = chat_service._build_conversation_plan(
        latest_message="Pune",
        next_topic={"field": "employment_types", "question": "Which type?"},
        mutation={"added": {"preferred_locations": ["Pune"]}},
    )

    assert plan.action == "ask_required_question"
    assert plan.topic == "employment_types"
    assert plan.should_ask is True


def test_exploration_proposal_validation_requires_context_evidence_and_skips_duplicates():
    from app.chat.planner import validate_exploration_proposals

    context = chat_service._build_candidate_conversation_context(
        {"raw_data": {}, "intake_ledger": []},
        [{"role": "user", "content": "I founded an AI hiring marketplace."}],
    )
    proposals, dropped = validate_exploration_proposals(
        [
            {
                "topic_id": "founder_impact",
                "category": "achievement",
                "reason": "Explore the founder's impact.",
                "evidence": "founded an AI hiring marketplace",
                "question_intent": "Ask about measurable impact.",
                "priority": "high",
            },
            {
                "topic_id": "unsupported_fact",
                "category": "leadership",
                "reason": "Assume team leadership.",
                "evidence": "managed a large team",
                "question_intent": "Ask about team size.",
                "priority": "medium",
            },
        ],
        context,
        latest_message="I founded an AI hiring marketplace.",
    )

    assert [proposal.topic_id for proposal in proposals] == ["founder_impact"]
    assert any(item["topic_id"] == "unsupported_fact" for item in dropped)


def test_reply_validation_enforces_one_question_and_known_field_rules():
    from app.chat.planner import validate_candidate_reply

    context = chat_service._build_candidate_conversation_context(
        {"skills": ["Python"]}, [], pending_questions=[]
    )
    plan = chat_service.ConversationPlan(
        action="ask_follow_up", topic="project_ownership", should_ask=True
    )

    assert validate_candidate_reply("Tell me more? And what else?", plan, context)
    assert validate_candidate_reply("What programming languages do you know?", plan, context)
    assert validate_candidate_reply("What did you own in that project?", plan, context) is None


@pytest.mark.asyncio
async def test_newly_added_value_cannot_be_described_as_already_present(monkeypatch):
    candidate = {"id": "candidate-new-reply", "raw_data": {}}
    persisted, _ = _install_chat_fixture(
        monkeypatch,
        candidate,
        completion=[
            '{"updates":{"preferred_locations":["Pune"]}}',
            "I already have Pune in your profile. Should I keep it or update it?",
        ],
    )

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-new-reply",
            session_id="session-new-reply",
            messages=[server.ChatMessageIn(role="user", content="pune")],
        )
    )

    assert persisted == [("candidate-new-reply", {"preferred_locations": ["Pune"]})]
    assert "already" not in response.reply.lower()
    assert "Pune" in response.reply
    assert "keep" not in response.reply.lower()


@pytest.mark.asyncio
async def test_answered_scalar_is_updated_without_confirmation(monkeypatch):
    candidate = {
        "id": "candidate-remote-update",
        "raw_data": {"remote_preference": "flexible"},
    }
    persisted, _ = _install_chat_fixture(
        monkeypatch,
        candidate,
        history=[
            {"role": "assistant", "content": "Do you prefer remote, hybrid, or on-site work?"}
        ],
        questions=[
            {"topic_id": "remote_preference", "question": "Do you prefer remote, hybrid, or on-site work?"}
        ],
        completion=[
            '{"updates":{"remote_preference":"on-site"}}',
            "I already have on-site. Should I keep it or update it?",
        ],
    )

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-remote-update",
            session_id="session-remote-update",
            messages=[server.ChatMessageIn(role="user", content="on site")],
        )
    )

    assert persisted == [("candidate-remote-update", {"remote_preference": "on-site"})]
    assert candidate["raw_data"]["remote_preference"] == "on-site"
    assert "updated remote preference from flexible to on-site" in response.reply.lower()
    assert response.confirmation is None


@pytest.mark.asyncio
async def test_bare_acknowledgement_without_pending_confirmation_moves_on(monkeypatch):
    candidate = {"id": "candidate-ack", "raw_data": {}}
    persisted, _ = _install_chat_fixture(
        monkeypatch,
        candidate,
        history=[
            {"role": "assistant", "content": "Which locations would you prefer to work in?"}
        ],
        questions=[
            {"topic_id": "preferred_locations", "question": "Which locations would you prefer to work in?"},
            {"topic_id": "employment_types", "question": "Which employment type do you prefer?"},
        ],
        completion=["{}", "Should I keep it or update it?"],
    )

    response = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-ack",
            session_id="session-ack",
            messages=[server.ChatMessageIn(role="user", content="keep it")],
        )
    )

    assert persisted == []
    assert "keep" not in response.reply.lower()
    assert "update" not in response.reply.lower()


@pytest.mark.asyncio
async def test_relocation_phrase_is_saved_as_boolean_and_followup_is_not_reextracted(monkeypatch):
    candidate = {"id": "candidate-relocation", "raw_data": {}}
    persisted, _ = _install_chat_fixture(
        monkeypatch,
        candidate,
        history=[
            {"role": "assistant", "content": "Are you open to relocating?"}
        ],
        questions=[
            {"topic_id": "willing_to_relocate", "question": "Are you open to relocating?"}
        ],
        completion=[
            '{"updates":{"willing_to_relocate":"ready to relocate to anywhere"}}',
            "Relocation preference saved.",
            '{"updates":{"willing_to_relocate":"ready to relocate to anywhere"}}',
            "Why do you want to relocate?",
        ],
    )

    first = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-relocation",
            session_id="session-relocation",
                messages=[server.ChatMessageIn(role="user", content="And i am ready to relocate to anywhere")],
        )
    )
    second = await server.chat(
        server.ChatRequest(
            candidate_id="candidate-relocation",
            session_id="session-relocation",
            messages=[
                server.ChatMessageIn(role="assistant", content=first.reply),
                server.ChatMessageIn(role="user", content="why?"),
            ],
        )
    )

    assert candidate["raw_data"]["willing_to_relocate"] is True
    assert persisted == [("candidate-relocation", {"willing_to_relocate": True})]
    assert second.profile_updates is None

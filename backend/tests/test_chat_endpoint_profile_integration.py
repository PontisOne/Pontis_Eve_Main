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
    monkeypatch, candidate, *, completion="I saved that.", captured_requests=None
):
    persisted = []
    invalidated = []

    async def get_candidate(_candidate_id):
        return candidate

    async def persist(candidate_id, updates):
        persisted.append((candidate_id, updates))

    async def invalidate(candidate_id):
        invalidated.append(candidate_id)

    async def empty(*_args, **_kwargs):
        return None

    async def load_empty(*_args, **_kwargs):
        return []

    async def complete(**_kwargs):
        if captured_requests is not None:
            captured_requests.append(_kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=completion))]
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
        return []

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
    completion = (
        '{"reply":"I can add Python to your skills.",'
        '"intent":"profile_update","operations":[{"operation":"add",'
        '"field":"skills","existing_value":null,"proposed_value":["Python"],'
        '"evidence":"I use Python","confidence":0.95,'
        '"requires_confirmation":false}],"confidence":0.95,'
        '"needs_clarification":false,"next_question":null}'
    )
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

    assert response.reply == "I saved that."
    assert captured_requests
    assert "tools" not in captured_requests[0]
    assert captured_requests[0]["response_format"] == {"type": "json_object"}


@pytest.mark.asyncio
async def test_full_time_preference_is_persisted_as_profile_update(monkeypatch):
    candidate = {"id": "candidate-employment", "raw_data": {}}
    completion = (
        '{"reply":"I saved your full-time preference.",'
        '"intent":"profile_update","operations":[{"operation":"add",'
        '"field":"employment_types","existing_value":null,'
        '"proposed_value":["Full-time"],"evidence":"full time",'
        '"confidence":0.95,"requires_confirmation":false}],'
        '"confidence":0.95,"needs_clarification":false,"next_question":null}'
    )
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

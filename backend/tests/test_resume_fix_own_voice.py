"""Fix My Resume talks like Eve: her own words when they are right, the
app's facts said again in her voice otherwise, and only this session."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import app.jobs.router as router
import app.resume_fix.chat_service as chat
from tests.test_resume_fix_chat import RESUME, chat_env  # noqa: F401 - fixture
from tests.test_resume_fix_human_copilot import ROLE_QUESTION, ROLES

KAFKA = {
    "section": "skills",
    "action": "add_skill",
    "content": "Kafka",
    "original_text": None,
    "target_entry_identifier": None,
}


# --- Eve's own reply after an edit ------------------------------------------


def test_own_reply_that_names_the_edit_is_kept() -> None:
    reply = "Nice, Kafka's on there now."
    assert chat.own_edit_reply(reply, [KAFKA], [KAFKA]) == reply


def test_own_reply_that_does_not_name_the_edit_is_not_used() -> None:
    assert chat.own_edit_reply("Sure thing!", [KAFKA], [KAFKA]) is None


def test_an_edit_eve_did_not_propose_needs_the_app_words() -> None:
    assert chat.own_edit_reply("Added Kafka.", [KAFKA], []) is None


def test_a_reply_asking_for_approval_is_not_a_done_reply() -> None:
    assert chat.own_edit_reply("Approve Kafka below?", [KAFKA], [KAFKA]) is None


def test_the_question_the_flow_needs_replaces_eves_own() -> None:
    reply = chat.own_edit_reply(
        "Added Kafka. Want to look at your summary?",
        [KAFKA],
        [KAFKA],
        "Did you use Kafka at Acme Pay?",
    )
    assert reply == "Added Kafka. Did you use Kafka at Acme Pay?"


def test_a_removal_must_name_what_was_removed() -> None:
    removal = {
        "section": "skills",
        "action": "remove_text",
        "original_text": "SQL",
        "content": "",
    }
    assert chat.own_edit_reply("Gone, SQL's off.", [removal], [removal])
    assert chat.own_edit_reply("Gone!", [removal], [removal]) is None


# --- The app's facts in Eve's voice -----------------------------------------


FACTS = (
    '"Python" is in your skills and summary. Should I change it everywhere, '
    "or just in one place?"
)


def test_a_faithful_retelling_is_accepted() -> None:
    said = (
        'Ah, "Python" shows up in your skills and summary. Everywhere, or just '
        "one spot?"
    )
    assert chat.keeps_the_facts(FACTS, said)


@pytest.mark.parametrize(
    "said",
    [
        "Python shows up twice. Everywhere or one spot?",  # quote dropped
        '"Python" is in two places.',  # question dropped
        '"Python" in two places? Everywhere? Or one?',  # extra questions
        'Done, I changed "Python" everywhere. Anything else?',  # false claim
        '{"message": "hi"}',
    ],
)
def test_an_unfaithful_retelling_is_rejected(said: str) -> None:
    assert not chat.keeps_the_facts(FACTS, said)


def test_approval_must_still_be_mentioned() -> None:
    facts = 'I\'d change "SQL" to "PostgreSQL". Approve it below if it looks right.'
    assert not chat.keeps_the_facts(facts, 'How about "SQL" to "PostgreSQL"?')
    assert chat.keeps_the_facts(
        facts, 'I\'d swap "SQL" for "PostgreSQL". Approve it below if you like it.'
    )


class _Client:
    def __init__(self, content: str) -> None:
        self.calls: list[list[dict[str, str]]] = []

        async def create(**kwargs: Any) -> Any:
            self.calls.append(kwargs["messages"])
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
            )

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))


@pytest.mark.asyncio
async def test_say_like_eve_returns_her_words_when_safe() -> None:
    said = '"Python" is in both your skills and summary. Everywhere, or one spot?'
    client = _Client(f'"{said}"')
    result = await chat.say_like_eve(client, "m", FACTS, [], "change python")
    assert result == said
    assert client.calls[0][-1]["content"] == "FACTS: " + FACTS


@pytest.mark.asyncio
async def test_say_like_eve_gives_up_when_unsafe() -> None:
    client = _Client("Done, I changed it everywhere!")
    assert await chat.say_like_eve(client, "m", FACTS, [], "change python") is None


# --- The route ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_app_words_are_said_in_eves_voice_and_kept_for_checks(
    chat_env,  # noqa: F811
    monkeypatch,
) -> None:
    store, _calls, replies = chat_env
    replies.append(
        {
            "message": "Sure thing!",
            "question": None,
            "document_changes": [
                {
                    **KAFKA,
                    "candidate_evidence": "add kafka",
                    "direct": True,
                    "all_occurrences": False,
                },
            ],
        }
    )
    seen: list[str] = []

    async def reword(_cid, _rid, _history, _latest, facts):
        seen.append(facts)
        return "Kafka's in your skills now. Did you use it at Acme Pay?"

    monkeypatch.setattr(router, "_say_like_eve", reword)
    result = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(message="add kafka to my skills", resume=RESUME),
    )
    said = "Kafka's in your skills now. Did you use it at Acme Pay?"
    assert result["message"] == said
    # No stock closing line in the facts Eve retells.
    assert len(seen) == 1
    assert seen[0].startswith("Done, I added Kafka to your skills; added")
    assert seen[0].endswith("Have you used it in Backend Engineer at Acme Pay?")
    stored = store[-1]
    assert stored["content"] == result["message"]
    assert stored["facts"] == seen[0]


@pytest.mark.asyncio
async def test_a_reworded_role_question_still_reads_the_answer(
    chat_env,  # noqa: F811
    monkeypatch,
) -> None:
    store, calls, _replies = chat_env
    store.append(
        {
            "id": "q",
            "role": "assistant",
            "content": "Where did Kubernetes come in for you?",
            "facts": ROLE_QUESTION,
            "document_changes": [],
        }
    )

    async def write(_client, _model, skill, entry, telemetry=None, **_options):
        return "Deployed n8n workflows on Kubernetes for client automations."

    monkeypatch.setattr(router, "resume_fix_write_skill_line", write)
    result = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="freelance", resume=ROLES)
    )
    assert calls == []
    [line] = result["document_changes"]
    assert (line["action"], line["target_entry"]) == ("add_detail", 1)


def test_stored_facts_come_back_with_the_message() -> None:
    row = {
        "id": 1,
        "role": "assistant",
        "content": "Where did Kubernetes come in?",
        "payload": {"document_changes": [], "facts": ROLE_QUESTION},
        "created_at": None,
    }
    message = chat._serialize_message(row)
    assert chat.asked_text(message) == ROLE_QUESTION
    plain = chat._serialize_message({**row, "payload": {"document_changes": []}})
    assert "facts" not in plain
    assert chat.asked_text(plain) == "Where did Kubernetes come in?"


# --- Only this session ----------------------------------------------------------


def test_context_holds_only_this_job_and_this_resume() -> None:
    import server  # noqa: F401 - configures the jobs service helpers
    from app.jobs import service

    candidate = {
        "name": "Asha Rao",
        "skills": ["Python", "Docker"],
        "summary": "Main profile summary",
        "parsed_resume_json": {"skills": ["Python"]},
        "raw_data": {"edited_resume": {"skills": ["Other job's skill"]}},
    }
    context = service.build_resume_chat_context(
        "cand", "rec", candidate, {"title": "Platform Engineer"}, {"skills": ["Python"]}
    )
    assert context["candidate"] == {"candidate_id": "cand", "name": "Asha Rao"}
    assert "canonical_candidate_profile" not in context["resume"]
    assert context["resume"]["latest_edited_resume"] is None
    assert "Main profile summary" not in str(context)
    assert "Other job's skill" not in str(context)


def test_main_profile_is_not_evidence_for_a_new_fact() -> None:
    context = {
        "candidate": {"skills": ["Docker"]},
        "resume": {"original_parsed_resume": {"skills": ["Python"]}},
    }
    trusted = chat.trusted_evidence_text(context, ["I used Kafka"])
    assert "docker" not in trusted
    assert "python" in trusted and "kafka" in trusted


def test_prompt_keeps_eve_to_this_session_and_checks_slips() -> None:
    prompt = chat.SYSTEM_PROMPT
    assert "You only know this session" in prompt
    assert "nothing here changes them" in prompt
    assert "Checking you understood" in prompt
    assert "A good copilot does not guess" in prompt
    assert "resume and profile in CONTEXT" not in prompt
    # The short-chat rule stays.
    assert "under 60 words" in prompt

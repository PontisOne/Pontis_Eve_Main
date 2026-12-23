"""Fix My Resume: job-scoped Eve chat, change validation and document edits."""

import uuid

import pytest
from docx import Document
from fastapi import HTTPException

import app.jobs.router as router
import app.resume_fix.chat_service as chat
import candidate_job_matching_service as matcher
from app.documents.docx_editor import UnsupportedDocxEdit, apply_changes

RESUME = {
    "name": "Asha Rao",
    "bio": "Backend engineer building Python services for payments.",
    "skills": ["Python", "FastAPI"],
    "work_experience": [
        {
            "company": "Acme Pay",
            "title": "Backend Engineer",
            "description": "• Built REST APIs in FastAPI.",
        }
    ],
    "projects": [],
    "education": [],
    "certifications": [],
}


def _context():
    return {
        "candidate": {"skills": ["Python", "FastAPI"], "summary": RESUME["bio"]},
        "resume": {
            "canonical_candidate_profile": {"skills": ["Python", "FastAPI"]},
            "original_parsed_resume": RESUME,
            "latest_edited_resume": None,
            "current_editable_resume": RESUME,
        },
        "job": {"title": "Platform Engineer", "experience_required": "5 years"},
        "matching": {
            "skill_gaps": [
                {
                    "skill": "Kubernetes",
                    "classification": "missing",
                    "explanation": "Kubernetes is missing.",
                }
            ],
            "missing_requirements": [],
        },
    }


def _change(**overrides):
    change = {
        "section": "skills",
        "action": "add_skill",
        "target_entry_identifier": None,
        "original_text": None,
        "content": "Kubernetes",
        "candidate_evidence": "I deployed our services on Kubernetes",
    }
    change.update(overrides)
    return change


@pytest.fixture
def chat_env(monkeypatch):
    """Isolate the routes: in-memory session store and a scripted Eve."""
    store: list[dict] = []
    eve_calls: list[dict] = []
    replies: list = []

    monkeypatch.setattr(router, "_authorize_candidate", lambda *_: None)

    async def context(candidate_id, rec_id, draft):
        current = {**RESUME, **(draft or {})}
        return _context(), current, None

    async def load(_factory, candidate_id, rec_id, limit=40):
        return [dict(item) for item in store]

    async def append(_factory, candidate_id, rec_id, messages):
        for message in messages:
            store.append(
                {
                    "id": str(uuid.uuid4()),
                    "role": message["role"],
                    "content": message["content"],
                    "document_changes": message.get("document_changes") or [],
                    **({"facts": message["facts"]} if message.get("facts") else {}),
                }
            )

    async def opening(_factory, candidate_id, rec_id, content):
        if not store:
            store.append(
                {"id": "open", "role": "assistant", "content": content, "document_changes": []}
            )

    async def clear(_factory, candidate_id, rec_id):
        store.clear()

    async def job_row(*_):
        return {"id": "job-1"}

    async def ask_eve(candidate_id, rec_id, context, history, message):
        eve_calls.append({"history": history, "message": message, "context": context})
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(router, "_resume_chat_context", context)
    monkeypatch.setattr(router, "load_resume_fix_messages", load)
    monkeypatch.setattr(router, "append_resume_fix_messages", append)
    monkeypatch.setattr(router, "insert_resume_fix_opening", opening)
    monkeypatch.setattr(router, "clear_resume_fix_messages", clear)
    monkeypatch.setattr(router, "_get_job_match_improvement_row", job_row)
    monkeypatch.setattr(router, "_ask_eve", ask_eve)

    async def keep_the_app_words(*_args):
        # Rewording is off here so each test sees the app's exact words; the
        # rewording itself is tested in test_resume_fix_own_voice.py.
        return None

    monkeypatch.setattr(router, "_say_like_eve", keep_the_app_words)

    async def no_written_line(*_args, **_kwargs):
        # No model call for a skill line here: the plain line stands in.
        return None

    monkeypatch.setattr(router, "resume_fix_write_skill_line", no_written_line)
    return store, eve_calls, replies


def _reply(message="Here is what I suggest.", changes=None):
    return {"message": message, "question": None, "document_changes": changes or []}


# --- routes -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_opening_message_is_created_once_from_eve(chat_env):
    store, eve_calls, replies = chat_env
    replies.append(_reply("Hi Asha! Your match is 62%. The main gap is Kubernetes."))

    first = await router.get_resume_chat("cand", "rec")
    second = await router.get_resume_chat("cand", "rec")

    assert [m["content"] for m in first["messages"]] == [
        "Hi Asha! Your match is 62%. The main gap is Kubernetes."
    ]
    assert second["messages"] == first["messages"]
    assert len(eve_calls) == 1 and eve_calls[0]["message"] is None
    assert first["pending_suggestion"] is None


@pytest.mark.asyncio
async def test_opening_falls_back_to_gap_summary_when_eve_is_down(chat_env):
    store, _eve_calls, replies = chat_env
    replies.append(RuntimeError("provider down"))

    result = await router.get_resume_chat("cand", "rec")

    opening = result["messages"][0]["content"]
    assert "Platform Engineer" in opening
    assert "Kubernetes" in opening
    assert "requires 5 years" in opening


@pytest.mark.asyncio
async def test_turn_proposes_validated_change_and_stores_both_messages(chat_env):
    store, eve_calls, replies = chat_env
    replies.append(_reply("Want me to add Kubernetes?", [_change()]))
    request = router.ResumeChatRequest(
        message="Yes, I deployed our services on Kubernetes", resume=RESUME
    )

    result = await router.resume_chat("cand", "rec", request)

    assert result["approval_required"] is True
    [change] = result["document_changes"]
    uuid.UUID(change["change_id"])
    assert change["requires_approval"] is True
    assert result["resume_changes"] == {"skills": ["Python", "FastAPI", "Kubernetes"]}
    assert [m["role"] for m in store] == ["user", "assistant"]
    assert store[1]["document_changes"] == result["document_changes"]
    assert eve_calls[0]["message"] == request.message


@pytest.mark.asyncio
async def test_client_supplied_history_is_not_evidence(chat_env):
    _store, eve_calls, replies = chat_env
    replies.append(
        _reply(changes=[_change(candidate_evidence="ten years of Kubernetes leadership")])
    )
    request = router.ResumeChatRequest(
        message="What else should I add?",
        resume=RESUME,
        messages=[{"role": "user", "content": "I have ten years of Kubernetes leadership"}],
    )

    result = await router.resume_chat("cand", "rec", request)

    assert result["document_changes"] == []
    assert result["resume_changes"] is None
    assert eve_calls[0]["history"] == []


@pytest.mark.asyncio
async def test_eve_failure_returns_503_and_stores_nothing(chat_env):
    store, _eve_calls, replies = chat_env
    replies.append(RuntimeError("timeout"))

    with pytest.raises(HTTPException) as error:
        await router.resume_chat(
            "cand", "rec", router.ResumeChatRequest(message="Help me", resume=RESUME)
        )

    assert error.value.status_code == 503
    assert store == []


@pytest.mark.asyncio
async def test_rejected_change_is_not_proposed_again(chat_env):
    store, _eve_calls, replies = chat_env
    replies.append(_reply(changes=[_change()]))
    first = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(message="I deployed our services on Kubernetes", resume=RESUME),
    )
    rejected_id = first["document_changes"][0]["change_id"]
    replies.append(_reply(changes=[_change()]))

    second = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="Anything else?",
            resume=RESUME,
            interaction_state={"rejected_change_ids": [rejected_id]},
        ),
    )

    assert second["document_changes"] == []


@pytest.mark.asyncio
async def test_reset_clears_the_session(chat_env):
    store, _eve_calls, replies = chat_env
    replies.append(_reply("Hello"))
    await router.get_resume_chat("cand", "rec")

    assert await router.reset_resume_chat("cand", "rec") == {"cleared": True}
    assert store == []


# --- change validation --------------------------------------------------------


def _trusted(*user_messages):
    return chat.trusted_evidence_text(_context(), list(user_messages))


def test_skill_without_candidate_evidence_is_dropped():
    changes = chat.finalize_changes(
        [_change(candidate_evidence="The job requires Kubernetes")], RESUME, _trusted("hello")
    )
    assert changes == []


def test_existing_skill_is_not_added_twice():
    changes = chat.finalize_changes(
        [_change(content="python", candidate_evidence="I use Python daily")],
        RESUME,
        _trusted("I use Python daily"),
    )
    assert changes == []


def test_summary_rewrite_replaces_original_text():
    rewrite = _change(
        section="summary",
        action="replace_text",
        original_text="Backend engineer building Python services for payments.",
        content="Backend engineer building Python platform services for payments.",
        candidate_evidence="Backend engineer building Python services",
    )
    [change] = chat.finalize_changes([rewrite], RESUME, _trusted())

    # Only the changed words are rewritten; the rest of the sentence stays.
    assert (change["original_text"], change["content"]) == (
        "services",
        "platform services",
    )
    assert chat.apply_changes_to_resume(RESUME, [change]) == {
        "bio": "Backend engineer building Python platform services for payments."
    }


def test_rewrite_of_text_not_in_resume_is_dropped():
    rewrite = _change(
        section="summary",
        action="replace_text",
        original_text="Seasoned architect with 15 years",
        content="Platform architect",
        candidate_evidence="resume summary",
    )
    assert chat.finalize_changes([rewrite], RESUME, _trusted()) == []


def test_rewrite_that_invents_a_metric_is_dropped():
    rewrite = _change(
        section="work_experience",
        action="replace_text",
        target_entry_identifier="Acme Pay",
        original_text="Built REST APIs in FastAPI.",
        content="Built 40 REST APIs in FastAPI serving 2M users.",
        candidate_evidence="Built REST APIs in FastAPI",
    )
    assert chat.finalize_changes([rewrite], RESUME, _trusted()) == []


def test_bullet_is_added_to_the_named_experience_entry():
    detail = _change(
        section="work_experience",
        action="add_detail",
        target_entry_identifier="Acme Pay",
        content="Deployed services to Kubernetes.",
        candidate_evidence="I deployed our services on Kubernetes",
    )
    [change] = chat.finalize_changes(
        [detail], RESUME, _trusted("I deployed our services on Kubernetes")
    )
    updated = chat.apply_changes_to_resume(RESUME, [change])

    assert updated["work_experience"][0]["description"] == (
        "• Built REST APIs in FastAPI.\n• Deployed services to Kubernetes."
    )
    assert RESUME["work_experience"][0]["description"] == "• Built REST APIs in FastAPI."


def test_long_added_line_is_dropped():
    detail = _change(
        section="work_experience",
        action="add_detail",
        target_entry_identifier="Acme Pay",
        content=" ".join(["Deployed services to Kubernetes"] * 7),
        candidate_evidence="I deployed our services on Kubernetes",
    )
    trusted = _trusted("I deployed our services on Kubernetes")
    assert chat.finalize_changes([detail], RESUME, trusted) == []


def test_line_already_in_the_entry_is_not_added_again():
    detail = _change(
        section="work_experience",
        action="add_detail",
        target_entry_identifier="Acme Pay",
        content="Built REST APIs in FastAPI.",
        candidate_evidence="Built REST APIs in FastAPI",
    )
    assert chat.finalize_changes([detail], RESUME, _trusted()) == []


def test_skill_or_line_added_elsewhere_is_not_offered_again():
    trusted = _trusted("I deployed our services on Kubernetes")
    line = _change(
        section="work_experience",
        action="add_detail",
        target_entry_identifier="Acme Pay",
        content="Deployed services to Kubernetes.",
    )
    already = [
        {"change_id": "x", "action": "add_skill", "content": "kubernetes"},
        {
            "change_id": "y",
            "action": "add_detail",
            "content": "deployed services to Kubernetes",
        },
    ]
    proposed = [_change(), line]
    kept = chat.finalize_changes(proposed, RESUME, trusted, existing_changes=already)
    assert kept == []
    assert len(chat.finalize_changes(proposed, RESUME, trusted)) == 2


@pytest.mark.asyncio
async def test_an_already_added_skill_still_gets_the_experience_question(chat_env):
    """Re-offering an added skill must not replace Eve's question about where
    the candidate used it with "nothing new to add"."""
    _store, eve_calls, replies = chat_env
    replies.append(
        _reply(
            "Add Kubernetes to your skills. Did you use it at Acme Pay?", [_change()]
        )
    )
    approved = {**_change(), "change_id": "approved-1", "requires_approval": True}

    result = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="I deployed our services on Kubernetes",
            resume={**RESUME, "document_changes": [approved]},
        ),
    )

    assert result["document_changes"] == []
    assert result["message"] == (
        "Kubernetes is in your skills. Did you use it at Acme Pay?"
    )
    # Eve is told which added skills still need a line in experience.
    assert eve_calls[0]["context"]["skills_without_experience_line"] == ["Kubernetes"]


@pytest.mark.asyncio
async def test_reply_says_so_when_the_skill_and_its_line_are_already_added(chat_env):
    _store, eve_calls, replies = chat_env
    replies.append(_reply("Add Kubernetes to your skills?", [_change()]))
    approved = {**_change(), "change_id": "approved-1", "requires_approval": True}
    line = {
        **_change(),
        "change_id": "approved-2",
        "section": "work_experience",
        "action": "add_detail",
        "target_entry_identifier": "Acme Pay",
        "content": "Deployed payment services on Kubernetes.",
    }

    result = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="I deployed our services on Kubernetes",
            resume={**RESUME, "document_changes": [approved, line]},
        ),
    )

    assert result["message"] == router._ALREADY_ADDED_MESSAGE
    assert eve_calls[0]["context"]["skills_without_experience_line"] == []


def test_prompt_asks_where_a_missing_skill_was_used_and_keeps_lines_short():
    prompt = chat.SYSTEM_PROMPT
    assert "Missing skill: also show it in experience" in prompt
    assert "Which role did you use Docker in" in prompt
    assert "ONE short line (at most 15 words)" in prompt


@pytest.mark.asyncio
async def test_missing_skill_then_experience_line_for_the_chosen_role(chat_env):
    _store, eve_calls, replies = chat_env
    role_answer = "At Acme Pay, I deployed our payment services on it"
    replies.append(
        _reply(
            "Add Kubernetes to your skills? Which role did you use it in?",
            [_change(candidate_evidence="I have used Kubernetes")],
        )
    )
    replies.append(
        _reply(
            "Add this line to Acme Pay?",
            [
                _change(
                    section="work_experience",
                    action="add_detail",
                    target_entry_identifier="Acme Pay",
                    content="Deployed payment services on Kubernetes.",
                    candidate_evidence=role_answer,
                )
            ],
        )
    )

    first = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(message="Yes, I have used Kubernetes", resume=RESUME),
    )
    [skill] = first["document_changes"]
    assert (skill["section"], skill["action"]) == ("skills", "add_skill")

    second = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(message=role_answer, resume=RESUME),
    )
    [line] = second["document_changes"]
    assert (line["section"], line["action"], line["target_entry"]) == (
        "work_experience",
        "add_detail",
        0,
    )
    assert line["content"] == "Deployed payment services on Kubernetes."
    assert len(eve_calls) == 2


def test_bullet_for_unknown_entry_is_dropped():
    detail = _change(
        section="work_experience",
        action="add_detail",
        target_entry_identifier="Globex",
        content="Deployed services to Kubernetes.",
    )
    assert (
        chat.finalize_changes([detail], RESUME, _trusted("I deployed our services on Kubernetes"))
        == []
    )


def test_unsupported_action_for_section_is_dropped():
    assert chat.finalize_changes([_change(section="skills", action="replace_text")], RESUME, "") == []


def test_pending_suggestion_skips_applied_and_rejected_changes():
    history = [
        {
            "role": "assistant",
            "content": "Add these?",
            "document_changes": [
                {"change_id": "a", "section": "skills", "action": "add_skill", "content": "Go"},
                {"change_id": "b", "section": "skills", "action": "add_skill", "content": "Rust"},
                {"change_id": "c", "section": "skills", "action": "add_skill", "content": "Kafka"},
            ],
        }
    ]
    pending = chat.pending_suggestion(history, RESUME, applied_ids={"a"}, rejected_ids={"b"})

    assert [change["change_id"] for change in pending["document_changes"]] == ["c"]
    assert pending["resume_changes"] == {"skills": ["Python", "FastAPI", "Kafka"]}
    assert chat.pending_suggestion(history, RESUME, {"a", "b", "c"}, set()) is None


def test_llm_turns_start_with_user_and_carry_context():
    history = [
        {"role": "assistant", "content": "Hi! Main gap: Kubernetes."},
        {"role": "user", "content": "I used it"},
        {"role": "assistant", "content": "Great, where?"},
    ]
    messages = chat.build_llm_messages(_context(), history, "At Acme Pay")

    assert messages[0]["role"] == "system" and "Platform Engineer" in messages[0]["content"]
    assert [m["role"] for m in messages[1:]] == ["user", "assistant", "user", "assistant", "user"]
    assert messages[-1]["content"] == "At Acme Pay"
    assert chat.build_llm_messages(_context(), [], None)[-1]["content"] == (
        chat.OPENING_INSTRUCTION
    )


@pytest.mark.asyncio
async def test_generate_reply_parses_fenced_json():
    class Completions:
        async def create(self, **kwargs):
            assert kwargs["response_format"]["json_schema"]["name"] == "eve_fix_my_resume"
            content = '```json\n{"message": " Hi ", "question": null, "document_changes": []}\n```'
            return type("R", (), {"choices": [type("C", (), {"message": type("M", (), {"content": content})})]})

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})})
    reply = await chat.generate_reply(client, "model", _context(), [], "hello")

    assert reply == {
        "message": "Hi",
        "question": None,
        "document_changes": [],
        "undo": {"scope": "none", "text": None},
    }


# --- documents and scoring ----------------------------------------------------


def _docx(path):
    document = Document()
    document.add_paragraph("Professional Summary")
    summary = document.add_paragraph()
    summary.add_run("Backend engineer building ")
    summary.add_run("Python services").bold = True
    summary.add_run(" for payments.")
    document.add_paragraph("Skills")
    document.add_paragraph("Python, FastAPI")
    document.save(str(path))


def test_docx_rewrite_replaces_paragraph_text_in_place(tmp_path):
    source, destination = tmp_path / "in.docx", tmp_path / "out.docx"
    _docx(source)
    apply_changes(
        source,
        destination,
        [
            {
                "section": "summary",
                "action": "replace_text",
                "original_text": "building Python services for payments.",
                "content": "building Python platform services for payments.",
            }
        ],
    )

    texts = [p.text for p in Document(str(destination)).paragraphs]
    assert texts[1] == "Backend engineer building Python platform services for payments."
    assert texts.count("Professional Summary") == 1
    assert Document(str(source)).paragraphs[1].text.endswith("Python services for payments.")


def test_docx_page_edit_finds_the_line_anywhere(tmp_path):
    source, destination = tmp_path / "in.docx", tmp_path / "out.docx"
    _docx(source)
    apply_changes(
        source,
        destination,
        [
            {
                "section": "document",
                "action": "replace_text",
                "original_text": "Python, FastAPI",
                "content": "Python, FastAPI, Kubernetes",
            }
        ],
    )
    texts = [p.text for p in Document(str(destination)).paragraphs]
    assert "Python, FastAPI, Kubernetes" in texts


def test_docx_rewrite_refuses_missing_text(tmp_path):
    source = tmp_path / "in.docx"
    _docx(source)
    with pytest.raises(UnsupportedDocxEdit):
        apply_changes(
            source,
            tmp_path / "out.docx",
            [
                {
                    "section": "summary",
                    "action": "replace_text",
                    "original_text": "not in the document",
                    "content": "new",
                }
            ],
        )


class _RecordingSession:
    def __init__(self, calls):
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def execute(self, statement, params=None):
        self.calls.append(params)

    async def commit(self):
        return None


@pytest.mark.asyncio
async def test_fix_my_resume_rescore_reports_instead_of_hiding():
    calls = []

    outcome = await matcher._mark_refreshed_recommendation_ineligible(
        lambda: _RecordingSession(calls), "cand", "rec", "target_role_mismatch", False
    )

    assert outcome == {"status": "ineligible", "reason": "target_role_mismatch"}
    assert calls == []

    hidden = await matcher._mark_refreshed_recommendation_ineligible(
        lambda: _RecordingSession(calls), "cand", "rec", "target_role_mismatch", True
    )
    assert hidden["status"] == "hidden"
    assert calls and calls[0]["reason"] == "target_role_mismatch"


@pytest.mark.asyncio
async def test_reply_does_not_promise_a_change_that_was_dropped(chat_env):
    store, _eve_calls, replies = chat_env
    replies.append(
        _reply(
            "I've added Kubernetes to your skills. Apply it?",
            [_change(candidate_evidence="ten years of Kubernetes leadership")],
        )
    )

    result = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(message="I know Kubernetes well", resume=RESUME),
    )

    assert result["document_changes"] == []
    assert result["message"] == router._NO_SAFE_CHANGE_MESSAGE
    assert store[-1]["content"] == router._NO_SAFE_CHANGE_MESSAGE


@pytest.mark.asyncio
async def test_an_undone_change_is_not_offered_again_after_reload(
    chat_env, monkeypatch
):
    store, _eve_calls, replies = chat_env
    replies.append(_reply("Want me to add Kubernetes?", [_change()]))
    first = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="I deployed our services on Kubernetes", resume=RESUME
        ),
    )
    change_id = first["document_changes"][0]["change_id"]

    async def context(candidate_id, rec_id, draft):
        scoped = {
            "applied_document_change_ids": [],
            "confirmation_state": {"removed_change_ids": [change_id]},
        }
        return _context(), dict(RESUME), scoped

    monkeypatch.setattr(router, "_resume_chat_context", context)
    result = await router.get_resume_chat("cand", "rec")

    assert result["pending_suggestion"] is None


def test_skills_without_experience_line_skip_skills_a_role_already_shows():
    added = [
        {"action": "add_skill", "content": "Kubernetes"},
        {"action": "add_skill", "content": "FastAPI"},
        {"action": "add_skill", "content": "Go"},
        {"action": "add_skill", "content": "Docker"},
        {"action": "add_detail", "content": "Packaged services with Docker."},
        {"action": "add_skill", "content": "kubernetes"},
    ]
    resume = {
        **RESUME,
        "work_experience": [
            {"company": "Google", "title": "Engineer", "description": "Used FastAPI."}
        ],
    }
    # FastAPI is in a role, Docker got its own line, and "Go" is not "Google".
    assert chat.skills_without_experience_line(added, resume) == ["Kubernetes", "Go"]


def test_experience_line_question_names_roles_or_projects():
    two_roles = {
        "work_experience": [
            {"company": "Acme Pay", "title": "Backend Engineer"},
            {"company": "Globex", "title": "Intern"},
        ]
    }
    assert chat.experience_line_question("Docker", two_roles) == (
        "Docker is in your skills. Which role did you use it in: "
        "Backend Engineer at Acme Pay or Intern at Globex?"
    )
    fresher = {"work_experience": [], "projects": [{"name": "Chat App"}]}
    assert chat.experience_line_question("Docker", fresher) == (
        "Docker is in your skills. Did you use it in Chat App?"
    )
    assert chat.experience_line_question("Docker", {"work_experience": []}) is None


def test_open_skill_stays_pending_after_a_follow_up_question():
    skill = {
        "change_id": "s1",
        "action": "add_skill",
        "section": "skills",
        "content": "Docker",
    }
    history = [
        {
            "role": "assistant",
            "content": "Add Docker. Which role?",
            "document_changes": [skill],
        },
        {"role": "user", "content": "Acme Pay"},
        {
            "role": "assistant",
            "content": "What did you use it for?",
            "document_changes": [],
        },
    ]
    pending = chat.pending_suggestion(history, RESUME, set(), set())
    assert [change["change_id"] for change in pending["document_changes"]] == ["s1"]
    assert pending["message"] == "What did you use it for?"
    assert chat.pending_suggestion(history, RESUME, {"s1"}, set()) is None



@pytest.mark.asyncio
async def test_opening_asks_about_a_skill_added_before_the_chat(chat_env, monkeypatch):
    """A skill picked before the editor opened still gets its experience line."""
    _store, eve_calls, replies = chat_env
    replies.append(_reply("Hi Asha! Did you use Kubernetes at Acme Pay?"))
    saved = [{**_change(), "change_id": "saved-1"}]

    async def context(candidate_id, rec_id, draft):
        scoped = {"parsed_resume_json": {"_applied_document_changes": saved}}
        return _context(), dict(RESUME), scoped

    monkeypatch.setattr(router, "_resume_chat_context", context)
    await router.get_resume_chat("cand", "rec")

    assert eve_calls[0]["context"]["skills_without_experience_line"] == ["Kubernetes"]

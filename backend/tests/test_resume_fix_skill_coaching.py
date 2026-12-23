"""Fix My Resume Eve works through the job's missing skills like a person
editing the resume: where was each one used, a line for each in that role,
a basic line for a skill the candidate has not used yet, and every edit the
candidate asks for, however many."""

from __future__ import annotations

import pytest

import app.jobs.router as router
import app.resume_fix.chat_service as chat
from tests.test_resume_fix_chat import chat_env  # noqa: F401 - fixture

RESUME = {
    "name": "Vaibhav K",
    "bio": "AI engineer at PontisOne building LLM products.",
    "skills": ["Python", "FastAPI"],
    "work_experience": [
        {
            "company": "PontisOne",
            "title": "AI Engineer",
            "description": "• Built RAG pipelines in Python.",
        },
        {
            "company": "Globex",
            "title": "Intern",
            "description": "• Wrote data cleaning scripts.",
        },
    ],
    "projects": [],
    "education": [],
    "certifications": [],
}
GAPS = ["Go", "JavaScript", "LangGraph"]


def _reply(message="Sure.", changes=None):
    return {"message": message, "question": None, "document_changes": changes or []}


def _eve(store, content):
    store.append(
        {
            "id": str(len(store)),
            "role": "assistant",
            "content": content,
            "document_changes": [],
        }
    )


@pytest.fixture
def gaps(monkeypatch):
    monkeypatch.setattr(router, "_resume_chat_gap_skills", lambda _context: list(GAPS))


@pytest.fixture
def lines(monkeypatch):
    written = []

    async def write(_client, _model, skill, entry, telemetry=None, **options):
        written.append((skill, entry["company"], bool(options.get("basic"))))
        return f"Built backend services with {skill} for internal tools."

    monkeypatch.setattr(router, "resume_fix_write_skill_line", write)
    return written


# --- the conversation from the bug report ----------------------------------


@pytest.mark.asyncio
async def test_used_both_at_pontis_adds_both_skills_and_a_line_each(
    chat_env,  # noqa: F811
    gaps,
    lines,
):
    store, calls, _replies = chat_env
    _eve(
        store,
        "Your match is 66%. Have you used Go or JavaScript in any project or role?",
    )

    result = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="yes i ahve used both of them in my pontis experience",
            resume=RESUME,
        ),
    )

    assert calls == []  # no full model turn needed
    assert lines == [("Go", "PontisOne", False), ("JavaScript", "PontisOne", False)]
    made = [(c["action"], c["content"]) for c in result["document_changes"]]
    assert made == [
        ("add_skill", "Go"),
        ("add_detail", "Built backend services with Go for internal tools."),
        ("add_skill", "JavaScript"),
        ("add_detail", "Built backend services with JavaScript for internal tools."),
    ]
    # Done at once: the candidate gave the facts, nothing waits on a card.
    assert all(c["direct"] for c in result["document_changes"])
    assert result["approval_required"] is False
    assert "changes I'd make" not in result["message"]
    # And straight on to the next skill.
    assert "LangGraph" in result["message"]


@pytest.mark.asyncio
async def test_a_line_for_each_skill_goes_in_the_role_they_named(
    chat_env,  # noqa: F811
    gaps,
    lines,
):
    store, calls, _replies = chat_env
    store.append(
        {
            "id": "u",
            "role": "user",
            "content": "I used them at pontis",
            "document_changes": [],
        }
    )
    _eve(store, "Nice, Go and JavaScript are in your skills.")
    added = [
        {"change_id": "g", "section": "skills", "action": "add_skill", "content": "Go"},
        {
            "change_id": "j",
            "section": "skills",
            "action": "add_skill",
            "content": "JavaScript",
        },
    ]

    result = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="now add a line for each skill in the experience",
            resume={**RESUME, "document_changes": added},
        ),
    )

    assert calls == []
    assert [skill for skill, _, _ in lines] == ["Go", "JavaScript"]
    assert {c["action"] for c in result["document_changes"]} == {"add_detail"}
    assert all(c["target_entry"] == 0 for c in result["document_changes"])


# --- a skill the candidate has not used --------------------------------------


@pytest.mark.asyncio
async def test_not_used_asks_whether_to_add_it_with_a_basic_line(
    chat_env,  # noqa: F811
    gaps,
):
    store, calls, _replies = chat_env
    _eve(
        store,
        "Next up: LangGraph. Have you used LangGraph in a role: AI Engineer at"
        " PontisOne or Intern at Globex? Or not yet?",
    )

    result = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="no, never", resume=RESUME)
    )

    assert calls == []
    assert result["document_changes"] == []
    assert "haven't used LangGraph yet" in result["message"]
    assert "basic line" in result["message"]
    assert "AI Engineer at PontisOne" in result["message"]


@pytest.mark.asyncio
async def test_yes_with_the_role_writes_a_basic_line_there(
    chat_env,  # noqa: F811
    gaps,
    lines,
):
    store, _calls, _replies = chat_env
    _eve(store, chat.unused_skill_question(["LangGraph"], RESUME))

    result = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="yes, globex", resume=RESUME)
    )

    assert lines == [("LangGraph", "Globex", True)]
    made = [(c["action"], c["target_entry"]) for c in result["document_changes"]]
    assert made == [("add_skill", None), ("add_detail", 1)]


@pytest.mark.asyncio
async def test_no_to_the_unused_skill_leaves_it_off_and_not_asked_again(
    chat_env,  # noqa: F811
    gaps,
):
    store, _calls, replies = chat_env
    _eve(store, chat.unused_skill_question(["LangGraph"], RESUME))
    replies.append(_reply("Ok."))

    result = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="no", resume=RESUME)
    )

    assert result["document_changes"] == []
    assert chat.declined_skills_from_history(store) == {"langgraph"}


def test_basic_line_fallback_claims_no_expertise():
    line = chat.skill_line_fallback("LangGraph", basic=True)
    assert "LangGraph" in line
    assert "production" not in line


# --- after approving on the card ----------------------------------------------


@pytest.mark.asyncio
async def test_approving_on_the_card_gets_a_reply_and_the_next_step(
    chat_env,  # noqa: F811
    gaps,
):
    store, calls, _replies = chat_env
    approved = {
        "change_id": "c1",
        "section": "skills",
        "action": "add_skill",
        "content": "Go",
    }

    result = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="Approved: Go in skills",
            resume={**RESUME, "document_changes": [approved]},
            approved_change_ids=["c1"],
        ),
    )

    assert calls == []
    assert result["document_changes"] == []
    assert "added Go to your skills" in result["message"]
    # Go has no line yet: Eve asks which role it goes in.
    assert "Which role did you use Go in" in result["message"]
    assert [m["role"] for m in store] == ["user", "assistant"]


# --- many edits, any place ------------------------------------------------------


def test_the_candidates_own_edits_are_not_cut_at_five():
    resume = {**RESUME, "skills": [f"Skill{i}" for i in range(8)]}
    removals = [
        {
            "section": "skills",
            "action": "remove_text",
            "target_entry_identifier": None,
            "original_text": f"Skill{i}",
            "content": "",
            "candidate_evidence": "remove all eight",
            "direct": True,
            "all_occurrences": False,
        }
        for i in range(8)
    ]
    kept = chat.finalize_changes(
        removals,
        resume,
        trusted_text="remove all eight",
        latest_message="remove " + ", ".join(f"Skill{i}" for i in range(8)),
    )
    assert len(kept) == 8


def test_the_same_words_in_several_places_ask_everywhere_or_one_place():
    question = chat.place_question("change pontisone to Pontis One", RESUME)
    assert question is not None
    assert "everywhere" in question


def test_eve_lists_each_suggestion_instead_of_a_count():
    message = chat.suggestion_message(
        [
            {"action": "add_skill", "content": "Docker", "_unsure": True},
            {
                "action": "add_detail",
                "content": "Containerised the API with Docker.",
                "target_entry_identifier": "PontisOne",
            },
        ],
        "Done!",
    )
    assert "Add Docker to your skills" in message
    assert 'Add under PontisOne: "Containerised the API with Docker."' in message
    assert "2 changes" not in message


def test_only_the_newest_suggestion_stays_open():
    old = {
        "change_id": "o",
        "action": "add_skill",
        "section": "skills",
        "content": "Rust",
    }
    skill = {
        "change_id": "s",
        "action": "add_skill",
        "section": "skills",
        "content": "Go",
    }
    new = {
        "change_id": "n",
        "action": "add_detail",
        "section": "work_experience",
        "content": "Built tools in Go.",
        "target_entry_identifier": "PontisOne",
    }
    history = [
        {
            "role": "assistant",
            "content": "Add Rust and Go?",
            "document_changes": [old, skill],
        },
        {"role": "user", "content": "add a line"},
        {"role": "assistant", "content": "How about this?", "document_changes": [new]},
    ]
    pending = chat.pending_suggestion(history, RESUME, set(), set())
    # Rust is replaced; Go stays, since the new line is about it.
    assert [c["change_id"] for c in pending["document_changes"]] == ["n", "s"]


# --- "add it": the skill and its line at once, used or not --------------------

OPENING = (
    "Hi Vaibhav, your match score is 67%. Gaps: Kubernetes, Docker, Kafka."
    " Have you used Docker in a project or at work?"
)


@pytest.fixture
def docker_gaps(monkeypatch):
    monkeypatch.setattr(
        router,
        "_resume_chat_gap_skills",
        lambda _context: ["Kubernetes", "Docker", "Kafka"],
    )


@pytest.mark.asyncio
async def test_yes_add_it_adds_the_skill_and_a_line_without_more_questions(
    chat_env,  # noqa: F811
    docker_gaps,
    lines,
):
    store, calls, _replies = chat_env
    _eve(store, OPENING)

    result = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="yes i have used it add it to my skills", resume=RESUME
        ),
    )

    assert calls == []
    assert lines == [("Docker", "PontisOne", False)]
    made = [(c["action"], c["direct"]) for c in result["document_changes"]]
    assert made == [("add_skill", True), ("add_detail", True)]
    # Eve chose the latest role herself, so she says where it went.
    assert "under PontisOne" in result["message"]
    assert "another role fits better" in result["message"]


@pytest.mark.asyncio
async def test_add_it_to_my_pontis_experience_uses_the_skill_asked_before(
    chat_env,  # noqa: F811
    docker_gaps,
    lines,
):
    store, calls, _replies = chat_env
    _eve(store, OPENING)
    store.append(
        {
            "id": "u",
            "role": "user",
            "content": "yes i have used it",
            "document_changes": [],
        }
    )
    _eve(store, "Where did you use it, and in which section should it go?")

    result = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="add it to my pontis experience and in skills", resume=RESUME
        ),
    )

    assert calls == []
    assert lines == [("Docker", "PontisOne", False)]
    assert [c["action"] for c in result["document_changes"]] == [
        "add_skill",
        "add_detail",
    ]


@pytest.mark.asyncio
async def test_add_it_for_me_without_having_used_it_writes_a_basic_line(
    chat_env,  # noqa: F811
    docker_gaps,
    lines,
):
    store, calls, _replies = chat_env
    _eve(
        store,
        "Got it. What did you do with Docker in your PontisOne role? Tell me in a"
        " few words and I'll write the line from that.",
    )

    result = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="i have not done anything but i know it. add it for me",
            resume=RESUME,
        ),
    )

    # No refusal, no "describe it": the skill and a basic line go in.
    assert calls == []
    assert lines == [("Docker", "PontisOne", True)]
    assert all(c["direct"] for c in result["document_changes"])


def test_the_opening_says_the_score_as_a_percent():
    context = {"matching": {"match_score": 0.67}}
    assert (
        router._score_as_percent("your match score is 0.67. Gaps", context)
        == "your match score is 67%. Gaps"
    )

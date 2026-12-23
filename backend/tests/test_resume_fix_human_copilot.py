"""Fix My Resume Eve reads requests the way a person would: she keeps the
resume's style, makes the change a correction spells out, and asks when she
is not sure instead of guessing."""

from __future__ import annotations

import pytest

import app.jobs.router as router
import app.resume_fix.chat_service as chat
from app.resume_fix.corrections import match_style, parse_correction
from tests.test_resume_fix_chat import chat_env  # noqa: F401 - fixture

RESUME = {
    "name": "Priya Nair",
    "bio": "Backend engineer building payment systems in Python.",
    "skills": ["Python", "FastAPI", "Redis"],
    "work_experience": [
        {
            "company": "Acme Pay",
            "title": "Backend Engineer",
            "description": (
                "• Built the payments ledger in Python.\n• Cut API latency with Redis."
            ),
        },
    ],
    "projects": [
        {
            "name": "VIRALBUG",
            "description": "• Bug tracker that groups duplicate reports.",
        }
    ],
    "education": [],
    "certifications": [],
}


def _raw(**fields):
    return {
        "section": "projects",
        "action": "replace_text",
        "target_entry_identifier": None,
        "original_text": None,
        "content": "",
        "candidate_evidence": "",
        "direct": True,
        "all_occurrences": False,
        **fields,
    }


def _finalize(message, raws, said_before="", outline=None, last_assistant=""):
    questions: list[str] = []
    changes = chat.finalize_changes(
        raws,
        RESUME,
        f"{RESUME} {said_before} {message}".casefold(),
        latest_message=message,
        said_before=said_before,
        outline=outline,
        last_assistant=last_assistant,
        questions=questions,
    )
    return changes, questions


def test_a_new_word_takes_the_resumes_capitals():
    assert match_style("VIRALBUG", "viral bug", "") == "VIRAL BUG"
    assert match_style("Built", "developed", "") == "Developed"
    assert match_style("Acme Pay", "acme payments ltd", "") == "Acme Payments Ltd"
    # Their own capitals, a pure change of capitals, or talk about case: kept.
    assert match_style("VIRALBUG", "Viral Bug", "") == "Viral Bug"
    assert match_style("Python", "python", "") == "python"
    assert match_style("VIRALBUG", "viral bug", "make it lowercase") == "viral bug"
    assert match_style("ME@MAIL.COM", "me@mail.com", "") == "me@mail.com"


@pytest.mark.parametrize(
    "message",
    [
        "that is not viralbug, that is viral bug",
        "it's viral bug not viralbug",
        "its not viralbug its viral bug",
        "not viralbug but viral bug.",
        "viralbug should be viral bug",
        "no, it's viral bug, not viralbug",
    ],
)
def test_corrections_are_read_however_they_are_phrased(message):
    assert parse_correction(message) == ("viralbug", "viral bug")


def test_a_description_is_not_taken_as_the_new_wording():
    assert parse_correction("viralbug should be two words") is None
    assert parse_correction("it is not working") is None


def test_viralbug_becomes_viral_bug_in_the_resumes_capitals():
    [edit], questions = _finalize(
        "that is not viralbug, that is viral bug",
        [_raw(original_text="viralbug", content="viral bug")],
    )

    assert (edit["original_text"], edit["content"]) == ("VIRALBUG", "VIRAL BUG")
    assert edit["direct"] is True and questions == []
    assert chat.describe_change(edit) == 'changed "VIRALBUG" to "VIRAL BUG"'


def test_changing_only_the_capitals_unasked_gets_a_question():
    changes, [question] = _finalize(
        "viralbug should be two words",
        [_raw(original_text="VIRALBUG", content="Viralbug")],
    )

    assert changes == []
    assert question.startswith('How should "VIRALBUG" be written?')


def test_a_word_in_several_places_is_asked_about_first():
    changes, [question] = _finalize(
        "change Python to Python 3",
        [_raw(section="skills", original_text="Python", content="Python 3")],
    )

    assert changes == []
    assert question == (
        '"Python" is in your summary, your skills and your Acme Pay role. Should'
        " I change it everywhere, or just in one place? Tell me which."
    )


def test_the_answer_to_which_place_makes_the_edit_there():
    [edit], questions = _finalize(
        "just in my skills",
        [_raw(section="skills", original_text="Python", content="Python 3")],
        said_before="change Python to Python 3",
    )

    assert questions == []
    assert (edit["section"], edit["content"], edit["direct"]) == (
        "skills",
        "Python 3",
        True,
    )
    assert edit["all_occurrences"] is False


def test_everywhere_is_only_the_candidates_call():
    # Eve marked every place, but the candidate never said so: ask.
    changes, [question] = _finalize(
        "change Python to Python 3",
        [
            _raw(
                section="skills",
                original_text="Python",
                content="Python 3",
                all_occurrences=True,
            )
        ],
    )
    assert changes == [] and "everywhere, or just in one place" in question

    [edit], _ = _finalize(
        "everywhere",
        [_raw(section="skills", original_text="Python", content="Python 3")],
        said_before="change Python to Python 3",
    )
    assert edit["all_occurrences"] is True
    assert chat.describe_change(edit).endswith("everywhere on your resume")


def test_wording_that_is_not_on_the_resume_is_quoted_back():
    changes, [question] = _finalize(
        "change Globex to Globex Corp",
        [_raw(original_text="Globex", content="Globex Corp")],
    )

    assert changes == []
    assert question.startswith('I couldn\'t find "Globex" on your resume')


def test_a_change_that_is_already_there_says_so():
    changes, [question] = _finalize(
        "Python",
        [_raw(section="skills", original_text="Redis", content="redis", direct=True)],
    )
    assert changes == []
    assert question.startswith('How should "Redis" be written?')

    # Typed in lowercase, the word is still the resume's VIRALBUG.
    changes, [question] = _finalize(
        "make it VIRALBUG", [_raw(original_text="viralbug", content="VIRALBUG")]
    )
    assert changes == [] and question.startswith('It already says "VIRALBUG"')


def test_keeping_only_the_start_of_a_line_is_a_removal():
    [edit], _ = _finalize(
        "remove the last line of my Acme Pay job",
        [
            _raw(
                section="work_experience",
                original_text="Python.\n• Cut API latency with Redis.",
                content="Python.",
            )
        ],
    )

    assert edit["action"] == "remove_text"
    assert edit["original_text"] == "Cut API latency with Redis."


def test_a_line_the_candidate_typed_is_added_at_once():
    [edit], _ = _finalize(
        "add a line to Acme Pay: Mentored two junior engineers on code reviews",
        [
            _raw(
                section="work_experience",
                action="add_detail",
                target_entry_identifier="Acme Pay",
                content="• Mentored two junior engineers on code reviews.",
                candidate_evidence="Mentored two junior engineers on code reviews",
            )
        ],
    )

    assert edit["direct"] is True


def test_a_line_eve_wrote_still_waits_for_approval():
    [edit], _ = _finalize(
        "I used Redis to cache payment lookups",
        [
            _raw(
                section="work_experience",
                action="add_detail",
                target_entry_identifier="Acme Pay",
                content="• Cached payment lookups in Redis.",
                candidate_evidence="I used Redis to cache payment lookups",
            )
        ],
    )

    assert edit["direct"] is False


def _node(key, kind, label, section, children=(), up=True, down=True):
    return {
        "key": key,
        "kind": kind,
        "label": label,
        "text": label,
        "section": section,
        "can_move_up": up,
        "can_move_down": down,
        "children": list(children),
    }


OUTLINE = [
    _node(
        "s:work",
        "section",
        "WORK EXPERIENCE",
        "work_experience",
        [
            _node(
                "e:acme",
                "entry",
                "Backend Engineer, Acme Pay",
                "work_experience",
                up=False,
            ),
            _node(
                "e:free",
                "entry",
                "N8N Workflow Developer, Freelance",
                "work_experience",
            ),
            _node("e:globex", "entry", "Intern, Globex", "work_experience", down=False),
        ],
        up=False,
    ),
    _node("s:projects", "section", "PROJECTS", "projects", down=False),
]


def _item(**fields):
    return _raw(
        **{
            "section": "work_experience",
            "action": "move_item",
            "content": "up",
            **fields,
        }
    )


def test_a_role_moves_above_another_role():
    [edit], _ = _finalize(
        "move my Freelance role above Acme Pay",
        [_item(target_entry_identifier="Freelance")],
        outline=OUTLINE,
    )

    assert (edit["item_key"], edit["direction"], edit["direct"]) == (
        "e:free",
        "up",
        True,
    )
    assert chat.describe_change(edit) == 'moved "N8N Workflow Developer, Freelance" up'


def test_moving_to_the_top_takes_as_many_steps_as_needed():
    edits, _ = _finalize(
        "move Globex to the top",
        [_item(target_entry_identifier="Globex")],
        outline=OUTLINE,
    )

    assert [(e["item_key"], e["direction"]) for e in edits] == [("e:globex", "up")] * 2
    assert len({e["change_id"] for e in edits}) == 2


def test_the_candidates_words_say_which_part_moves():
    # Eve named the wrong part; "move the projects section above work
    # experience" is still read right.
    [edit], _ = _finalize(
        "move the projects section above work experience",
        [_item(content="up")],
        outline=OUTLINE,
    )

    assert (edit["item_key"], edit["section"], edit["direction"]) == (
        "s:projects",
        "projects",
        "up",
    )


def test_a_part_that_cannot_move_says_why():
    changes, [question] = _finalize(
        "move Acme Pay up", [_item(target_entry_identifier="Acme Pay")], outline=OUTLINE
    )

    assert changes == []
    assert question == '"Backend Engineer, Acme Pay" is already at the top.'


def test_a_whole_role_goes_only_after_a_yes():
    raw = _raw(
        section="work_experience",
        action="remove_item",
        target_entry_identifier="Freelance",
    )

    [asked], _ = _finalize("remove my Freelance role", [raw], outline=OUTLINE)
    assert asked["direct"] is False
    assert chat.suggestion_message([asked], "Done.").startswith(
        'Shall I remove "N8N Workflow Developer, Freelance" from this resume?'
    )

    [removed], _ = _finalize(
        "yes",
        [raw],
        outline=OUTLINE,
        last_assistant="Remove your Freelance role from this resume?",
    )
    assert removed["direct"] is True


def test_eve_keeps_her_own_question_but_never_repeats_it():
    message = "Done. Did you use Redis at Acme Pay?"

    assert chat.own_question(message, None) == "Did you use Redis at Acme Pay?"
    assert chat.own_question(message, None, ["Did you use Redis at Acme Pay?"]) is None
    assert chat.own_question("Done. Shall I apply it?", None) is None


@pytest.mark.asyncio
async def test_route_makes_a_correction_eve_missed(chat_env):  # noqa: F811
    _store, _calls, replies = chat_env
    replies.append(
        {
            "message": "Sure!",
            "question": None,
            "document_changes": [],
            "undo": {"scope": "none", "text": None},
        }
    )
    request = router.ResumeChatRequest(
        message="that's not Acme Pay, it's acme payments", resume={}
    )

    result = await router.resume_chat("cand", "rec", request)

    [edit] = result["document_changes"]
    assert result["direct_change_ids"] == [edit["change_id"]]
    assert result["message"].startswith(
        'Done, I changed "Acme Pay" to "Acme Payments", in your resume\'s capitals.'
    )


@pytest.mark.asyncio
async def test_route_asks_which_place_then_changes_every_one(chat_env):  # noqa: F811
    _store, _calls, replies = chat_env
    skills_only = {
        "section": "skills",
        "action": "replace_text",
        "target_entry_identifier": None,
        "original_text": "Python",
        "content": "Python 3",
        "candidate_evidence": "",
        "direct": True,
        "all_occurrences": False,
    }
    none = {"scope": "none", "text": None}
    replies.append(
        {
            "message": "Done!",
            "question": None,
            "document_changes": [skills_only],
            "undo": none,
        }
    )
    replies.append(
        {"message": "Okay.", "question": None, "document_changes": [], "undo": none}
    )

    first = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="change Python to Python 3")
    )
    assert first["document_changes"] == []
    assert first["message"] == (
        '"Python" is in your summary and your skills. Should I change it'
        " everywhere, or just in one place? Tell me which."
    )

    second = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="everywhere")
    )
    [edit] = second["document_changes"]
    assert edit["all_occurrences"] is True and edit["direct"] is True
    assert second["message"].startswith(
        'Done, I changed "Python" to "Python 3" everywhere on your resume.'
    )


@pytest.mark.parametrize(
    ("message", "scope"),
    [
        ("undo that", "last"),
        ("revert it", "last"),
        ("go back", "last"),
        ("undo all", "all"),
        ("please undo everything", "all"),
        ("undo the Docker change", "matching"),
        ("I like that", "none"),
    ],
)
def test_undo_is_read_from_the_candidates_words(message, scope):
    assert (
        chat.undo_from_words(message, {"scope": "none", "text": None})["scope"] == scope
    )


def test_eves_own_undo_wins():
    undo = {"scope": "all", "text": None}
    assert chat.undo_from_words("undo that", undo) == undo


def test_a_question_is_not_mistaken_for_an_edit():
    assert chat.is_plain_question("will these edits change my main profile?")
    assert not chat.is_plain_question("can you add Docker to my skills?")
    assert not chat.is_plain_question("add Docker")


@pytest.mark.asyncio
async def test_eve_never_says_done_when_nothing_changed(chat_env):  # noqa: F811
    _store, _calls, replies = chat_env
    replies.append(
        {
            "message": "Done, I've removed SQL from your skills.",
            "question": None,
            "document_changes": [],
            "undo": {"scope": "none", "text": None},
        }
    )

    result = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="change it")
    )

    assert result["document_changes"] == []
    assert result["message"] == router._NOTHING_CHANGED_MESSAGE


def test_ask_eve_on_a_part_says_what_it_is_as_it_reads():
    assert chat.focus_message(
        {
            "kind": "bullet",
            "section": "work_experience",
            "text": "Cut API latency with Redis.",
        }
    ) == (
        'That\'s a line in your work experience: "Cut API latency with Redis.".'
        " What would you like to do with it? I can reword it, fix a word in it,"
        " or remove it."
    )
    assert chat.focus_message({"kind": "skill", "text": "Redis"}).startswith(
        'That\'s a skill in your skills: "Redis".'
    )
    assert "move it, or remove it" in chat.focus_message(
        {"kind": "entry", "text": "Backend Engineer, Acme Pay"}
    )


def test_undo_options_list_newest_first_with_the_named_ones_ticked():
    changes = [
        {"change_id": "a", "action": "add_skill", "content": "Docker"},
        {
            "change_id": "b",
            "action": "replace_text",
            "original_text": "VIRALBUG",
            "content": "VIRAL BUG",
        },
        {
            "change_id": "c",
            "action": "add_detail",
            "content": "• Mentored two junior engineers.",
        },
    ]

    assert chat.undo_options(changes, ["c"]) == [
        {
            "change_id": "c",
            "label": 'Added "Mentored two junior engineers."',
            "checked": True,
        },
        {
            "change_id": "b",
            "label": 'Changed "VIRALBUG" to "VIRAL BUG"',
            "checked": False,
        },
        {"change_id": "a", "label": "Added Docker to your skills", "checked": False},
    ]
    # Only this job's changes can be undone.
    assert [c["change_id"] for c in chat.picked_for_undo(["b", "x"], changes)] == ["b"]


@pytest.mark.asyncio
async def test_route_answers_ask_eve_without_guessing_an_edit(chat_env):  # noqa: F811
    _store, calls, _replies = chat_env
    focus = {
        "kind": "bullet",
        "section": "work_experience",
        "text": "Built REST APIs in FastAPI.",
        "ask_only": True,
    }

    result = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message='About "Built REST APIs in FastAPI."', focus=focus
        ),
    )

    assert calls == []
    assert result["document_changes"] == []
    assert result["message"].startswith(
        'That\'s a line in your work experience: "Built REST APIs in FastAPI.".'
    )


@pytest.mark.asyncio
async def test_a_question_about_a_picked_part_reaches_eve_with_it(chat_env):  # noqa: F811
    _store, calls, replies = chat_env
    replies.append(
        {
            "message": "It reads well.",
            "question": None,
            "document_changes": [],
            "undo": {"scope": "none", "text": None},
        }
    )

    await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="is this line good for the job?",
            focus={
                "kind": "bullet",
                "section": "work_experience",
                "text": "Built REST APIs in FastAPI.",
            },
        ),
    )

    assert calls[0]["context"]["focused_part"] == {
        "kind": "bullet",
        "section": "work_experience",
        "text": "Built REST APIs in FastAPI.",
    }


def test_remove_this_and_change_this_name_the_picked_part():
    skill = {"kind": "skill", "section": "skills", "text": "Redis"}

    assert chat.focus_change("remove this", skill)["action"] == "remove_text"
    assert (
        chat.focus_change("please delete this skill", skill)["original_text"] == "Redis"
    )
    rename = chat.focus_change('change it to "Redis Streams"', skill)
    assert (rename["action"], rename["content"]) == ("replace_text", "Redis Streams")
    role = {"kind": "entry", "section": "work_experience", "text": "Engineer, Acme Pay"}
    assert chat.focus_change("remove this", role)["action"] == "remove_item"
    assert chat.focus_change("make this sound stronger", skill) is None


@pytest.mark.asyncio
async def test_route_removes_the_picked_skill(chat_env):  # noqa: F811
    _store, _calls, replies = chat_env
    replies.append(
        {
            "message": "Which part do you mean?",
            "question": None,
            "document_changes": [],
            "undo": {"scope": "none", "text": None},
        }
    )

    result = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="remove this",
            focus={"kind": "skill", "section": "skills", "text": "FastAPI"},
        ),
    )

    [edit] = result["document_changes"]
    assert (edit["action"], edit["original_text"]) == ("remove_text", "FastAPI")
    assert result["direct_change_ids"] == [edit["change_id"]]


def test_a_clarifying_question_is_not_kept_after_the_edit_is_made():
    assert chat.own_question("Done. Did you mean the project name?", None) is None
    assert chat.own_question("Done. Which part do you want removed?", None) is None


ROLES = {
    **RESUME,
    "skills": ["Python", "Kubernetes"],
    "work_experience": [
        {
            "company": "PONTISONE",
            "title": "AI Engineer",
            "description": "• Built agents.",
        },
        {
            "company": "Freelance",
            "title": "N8N Workflow Developer",
            "description": "• Built n8n workflows for clients.",
        },
        {
            "company": "Infoz IT Solutions",
            "title": "AWS DevOps Intern",
            "description": "• Set up CI pipelines.",
        },
    ],
}
ROLE_QUESTION = (
    "Which role did you use Kubernetes in: AI Engineer at PONTISONE, N8N Workflow"
    " Developer at Freelance or AWS DevOps Intern at Infoz IT Solutions?"
)


@pytest.mark.parametrize("answer", ["at free...", "freelance", "the freelnce one"])
def test_a_short_or_misspelt_role_answer_finds_the_role(answer):
    named = chat.role_answer(answer, ROLE_QUESTION, ROLES)

    assert named is not None
    assert (named["section"], named["entry"]) == ("work_experience", 1)
    assert named["message"] == (
        "Got it: N8N Workflow Developer at Freelance. What did you do with"
        " Kubernetes there? Tell me in a few words and I'll write the line."
    )


def test_role_answer_leaves_unclear_or_full_answers_to_eve():
    assert chat.role_answer("at free...", "Add Kubernetes?", ROLES) is None
    assert chat.role_answer("not sure", ROLE_QUESTION, ROLES) is None
    # They already said what they did: Eve writes the line from it.
    assert (
        chat.role_answer(
            "freelance, I deployed client workflows on clusters", ROLE_QUESTION, ROLES
        )
        is None
    )


def test_only_a_past_claim_without_a_question_counts_as_done():
    assert chat.claims_done("Done, I've removed SQL from your skills.")
    assert not chat.claims_done("Got it. I'll add a Kubernetes line there.")
    assert not chat.claims_done("I added it before. Which role was it?")


def test_a_skill_line_eve_wrote_waits_for_approval_without_asking_what_they_did():
    detail = {
        "section": "work_experience",
        "action": "add_detail",
        "target_entry_identifier": "Freelance",
        "original_text": None,
        "content": "Managed Kubernetes clusters for container orchestration.",
        "candidate_evidence": "add a line regarding kubernetes in freelance",
        "direct": False,
        "all_occurrences": False,
    }
    questions: list[str] = []
    said = "add a line regarding kubernetes in freelance"

    # Eve writes skill lines herself: she never asks them to describe it.
    [kept] = chat.finalize_changes(
        [detail], ROLES, said, latest_message=said, questions=questions
    )
    assert kept["direct"] is False  # her own wording: the candidate approves it
    assert questions == []

    told = "I deployed client n8n workflows on kubernetes clusters"
    [line] = chat.finalize_changes(
        [
            {
                **detail,
                "content": "Deployed client n8n workflows on Kubernetes clusters.",
                "candidate_evidence": told,
            }
        ],
        ROLES,
        told,
        latest_message=told,
    )
    assert line["target_entry"] == 1


@pytest.mark.asyncio
async def test_route_adds_the_line_eve_writes_for_the_picked_role(
    chat_env,  # noqa: F811
    monkeypatch,
):
    store, calls, _replies = chat_env
    store.append(
        {
            "id": "q",
            "role": "assistant",
            "content": ROLE_QUESTION,
            "document_changes": [],
        }
    )
    asked = []

    async def write(_client, _model, skill, entry, telemetry=None, **_options):
        asked.append((skill, entry["company"]))
        return "Deployed n8n workflows on Kubernetes for client automations."

    monkeypatch.setattr(router, "resume_fix_write_skill_line", write)

    result = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="at free...", resume=ROLES)
    )

    assert calls == []  # no full Eve turn: one small call wrote the line
    assert asked == [("Kubernetes", "Freelance")]
    [line] = result["document_changes"]
    assert (line["action"], line["target_entry"], line["direct"]) == (
        "add_detail",
        1,
        True,
    )
    # Eve's own technical line goes in as written: no role or company in it.
    line_text = "Deployed n8n workflows on Kubernetes for client automations."
    assert line["content"] == line_text
    assert result["message"].startswith(f'Done, I added "{line_text}"')


@pytest.mark.asyncio
async def test_route_adds_a_factual_line_when_no_line_comes_back(
    chat_env,  # noqa: F811
    monkeypatch,
):
    store, calls, _replies = chat_env
    store.append(
        {
            "id": "q",
            "role": "assistant",
            "content": ROLE_QUESTION,
            "document_changes": [],
        }
    )

    async def write(*_args, **_kwargs):
        return None

    monkeypatch.setattr(router, "resume_fix_write_skill_line", write)

    result = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="at free...", resume=ROLES)
    )

    assert calls == []
    [line] = result["document_changes"]
    assert line["content"] == chat.skill_line_fallback("Kubernetes")
    assert "Freelance" not in line["content"]
    assert line["direct"] is True


def test_a_yes_applies_the_line_eve_offered():
    offered = {
        "change_id": "x",
        "section": "work_experience",
        "action": "add_detail",
        "target_entry": 1,
        "content": "Ran n8n workers on a small Kubernetes cluster.",
        "direct": False,
    }
    again = {
        **offered,
        "change_id": "y",
        "content": "• Ran n8n workers on a small Kubernetes cluster.",
    }

    [line] = chat.promote_confirmed([again], "yes", "Approve it below?", [offered])
    assert line["direct"] is True
    [line] = chat.promote_confirmed([again], "hmm, not sure", "Approve it?", [offered])
    assert line["direct"] is False


def test_a_line_from_what_they_just_told_eve_goes_in_at_once():
    asked = (
        "Got it: N8N Workflow Developer at Freelance. What did you do with"
        " Kubernetes there? Tell me in a few words and I'll write the line."
    )
    told = "I deployed the client n8n workflows on kubernetes"
    line = {
        "section": "work_experience",
        "action": "add_detail",
        "content": "Deployed client n8n workflows on Kubernetes.",
        "direct": False,
    }
    invented = {
        **line,
        "content": "Managed Kubernetes clusters for container orchestration.",
    }

    promoted = chat.promote_confirmed([line, invented], told, asked, [])
    assert [change["direct"] for change in promoted] == [True, False]
    assert chat.describe_change({**line, "content": "• Ran it."}) == 'added "Ran it."'


def test_a_named_role_skips_the_which_role_question():
    assert chat.experience_line_question(
        "Kubernetes",
        ROLES,
        lead=False,
        said="add a line regarding kubernetes in freelance",
    ) == (
        "Got it: N8N Workflow Developer at Freelance. What did you do with"
        " Kubernetes there? Tell me in a few words and I'll write the line."
    )
    assert chat.experience_line_question(
        "Kubernetes", ROLES, lead=False, said="add kubernetes"
    ).startswith("Which role did you use Kubernetes in:")
    assert chat.direct_edit_message('added "Ran it."', None).startswith(
        'Done, I added "Ran it." '
    )


def test_the_question_names_a_skill_not_listed_yet():
    resume = {**ROLES, "skills": ["Python"]}
    said = "add a line regarding kubernetes in freelance"
    detail = {
        "section": "work_experience",
        "action": "add_detail",
        "target_entry_identifier": "Freelance",
        "original_text": None,
        "content": "Managed Kubernetes clusters for container orchestration.",
        "candidate_evidence": said,
        "direct": False,
        "all_occurrences": False,
    }
    questions: list[str] = []

    chat.finalize_changes(
        [detail],
        resume,
        said,
        latest_message=said,
        questions=questions,
        candidate_said=said,
    )

    assert questions == [
        "What did you do with Kubernetes in your Freelance role? Tell me in a few"
        " words and I'll write the line from that."
    ]
    assert (
        chat.suggestion_message(
            [{"action": "add_skill", "content": "Kubernetes", "_unsure": True}], ""
        )
        == "Add Kubernetes to your skills? Approve it below if that's right."
    )


def test_a_line_request_naming_skill_and_role_is_read():
    named = chat.line_request("add a line regarding kubernetes in freelance", ROLES)
    assert (named["skill"], named["entry"]) == ("Kubernetes", 1)
    assert chat.line_request("add kubernetes", ROLES) is None
    assert chat.line_request("add a line about kubernetes", ROLES) is None


def test_a_line_request_for_an_unlisted_skill_names_it():
    resume = {**ROLES, "skills": ["Python"]}
    named = chat.line_request("add a line regarding kubernetes in freelance", resume)
    assert (named["skill"], named["entry"]) == ("Kubernetes", 1)
    assert chat.line_request("add a line about it in freelance", resume) is None

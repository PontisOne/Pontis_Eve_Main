"""Fix My Resume: Eve carries out the candidate's own edits.

Rename, fix a typo, remove a line or skill, change something everywhere,
undo: applied at once (``direct``) and only to the words that change.
"""

import uuid

import fitz
import pytest
from docx import Document

import app.jobs.router as router
import app.resume_fix.chat_service as chat
from app.documents.docx_editor import apply_changes as apply_docx_changes
from app.documents.pdf_inplace_editor import edit_pdf_in_place
from app.documents.text_diff import narrow_edit
from tests.test_pdf_inplace_editor import change, line_at, parsed_lines, single_column
from tests.test_resume_fix_chat import RESUME, chat_env  # noqa: F401 - fixture

DOC_RESUME = {
    "name": "Asha Rao",
    "email": "asha@example.com",
    "bio": "Backend engineer.",
    "skills": ["Python", "Docker", "SQL"],
    "work_experience": [
        {
            "title": "Engineer",
            "company": "PontisOne Pvt Ltd",
            "description": ["Built APIs at PontisOne", "Led the release train"],
        }
    ],
    "projects": [],
    "education": [],
    "certifications": [],
}
DOC_TEXT = (
    "Asha Rao\nasha@example.com\nSKILLS\nPython, Docker, SQL\nEXPERIENCE\n"
    "Engineer, PontisOne Pvt Ltd\n• Built APIs at PontisOne\n• Led the release train"
)


def _edit(message, **fields):
    raw = {
        "section": "work_experience",
        "action": "replace_text",
        "target_entry_identifier": None,
        "original_text": None,
        "content": "",
        "candidate_evidence": "",
        "direct": True,
        "all_occurrences": False,
        **fields,
    }
    return chat.finalize_changes(
        [raw], DOC_RESUME, "trusted", document_text=DOC_TEXT, latest_message=message
    )


# --- what Eve's edit turns into ------------------------------------------------


def test_rename_touches_only_the_changed_word():
    [edit] = _edit(
        "change PontisOne to Pontis One everywhere",
        original_text="PontisOne",
        content="Pontis One",
        all_occurrences=True,
    )
    assert (edit["original_text"], edit["content"]) == ("PontisOne", "Pontis One")
    assert edit["direct"] is True and edit["all_occurrences"] is True
    assert chat.apply_changes_to_resume(DOC_RESUME, [edit])["work_experience"] == [
        {
            "title": "Engineer",
            "company": "Pontis One Pvt Ltd",
            "description": ["Built APIs at Pontis One", "Led the release train"],
        }
    ]


def test_a_misspelled_target_is_matched_to_the_resume_wording():
    [edit] = _edit(
        "change pontisoen pvt ltd to Pontis One",
        original_text="pontisoen pvt ltd",
        content="Pontis One pvt ltd",
    )
    assert edit["original_text"] == "PontisOne Pvt Ltd"
    assert edit["content"] == "Pontis One Pvt Ltd"


def test_a_guess_between_two_places_is_not_made():
    # "Docker" is a whole word of two skills: removing it is a guess.
    resume = {**DOC_RESUME, "skills": ["Docker", "Docker Compose"]}
    raw = {
        "section": "skills",
        "action": "remove_text",
        "target_entry_identifier": None,
        "original_text": "Dockr",
        "content": "",
        "candidate_evidence": "",
        "direct": True,
        "all_occurrences": False,
    }
    assert chat.fuzzy_locate("Dockr", "Docker, Docker Compose") == "Docker"
    assert chat.fuzzy_locate("Dok", "Docker") is None  # too short to guess
    assert (
        chat.finalize_changes(
            [raw],
            resume,
            "t",
            document_text="Docker\nDocker Compose",
            latest_message="remove dockr",
        )
        == []
    )


def test_header_name_can_be_changed():
    [edit] = _edit(
        "change my name to Asha Rani Rao",
        section="header",
        original_text="Asha Rao",
        content="Asha Rani Rao",
    )
    assert chat.apply_changes_to_resume(DOC_RESUME, [edit]) == {"name": "Asha Rani Rao"}


def test_a_direct_edit_cannot_bring_in_words_the_candidate_did_not_type():
    assert (
        _edit(
            "fix my name",
            section="header",
            original_text="Asha Rao",
            content="Dr. Asha Rao, PhD",
        )
        == []
    )


def test_remove_a_skill_and_a_bullet_then_restore_them_on_undo():
    [skill] = _edit(
        "remove docker", section="skills", action="remove_text", original_text="Docker"
    )
    [bullet] = _edit(
        "delete the release train line",
        action="remove_text",
        original_text="Led the release train",
    )
    applied = chat.apply_changes_to_resume(DOC_RESUME, [skill, bullet])
    assert applied["skills"] == ["Python", "SQL"]
    assert applied["work_experience"][0]["description"] == ["Built APIs at PontisOne"]
    restored = chat.revert_changes_from_resume(
        {**DOC_RESUME, **applied}, [skill, bullet]
    )
    assert restored["skills"] == ["Python", "SQL", "Docker"]
    assert "Led the release train" in restored["work_experience"][0]["description"]


def test_undo_picks_the_last_all_or_matching_changes():
    changes = [
        {"change_id": str(uuid.uuid4()), "content": c, "original_text": None}
        for c in ("Docker", "Kubernetes", "Led releases")
    ]
    ids = [item["change_id"] for item in changes]
    assert chat.resolve_undo({"scope": "last", "text": None}, changes) == ids[-1:]
    assert (
        chat.resolve_undo({"scope": "all", "text": None}, [*changes, changes[0]]) == ids
    )
    assert (
        chat.resolve_undo({"scope": "matching", "text": "kubernetes"}, changes)
        == ids[1:2]
    )
    assert chat.resolve_undo({"scope": "none", "text": None}, changes) == []


def test_later_edits_see_the_current_wording():
    [rename] = _edit(
        "change PontisOne to Pontis One",
        original_text="PontisOne Pvt Ltd",
        content="Pontis One Pvt Ltd",
    )
    text = chat.document_text_with_changes(DOC_TEXT, [rename])
    assert "Engineer, Pontis One Pvt Ltd" in text
    assert "Built APIs at PontisOne" in text


def test_narrow_edit_keeps_shared_words():
    text = "Engineer, PontisOne Pvt Ltd"
    assert narrow_edit(text, 10, len(text), "Pontis One Pvt Ltd") == (
        10,
        19,
        "Pontis One",
    )
    assert narrow_edit("Asha Rao", 0, 8, "Asha Rani Rao") == (5, 8, "Rani Rao")


# --- the candidate's own PDF ---------------------------------------------------


def test_pdf_rename_keeps_the_rest_of_the_line():
    source = single_column()
    result = edit_pdf_in_place(
        source,
        [
            change(
                section="work_experience",
                action="replace_text",
                original_text="Backend Engineer, Company0 Pay",
                content="Backend Engineer, Company Zero Pay",
            )
        ],
    )
    assert result.fallback_ids == []
    text = " ".join(parsed_lines(result.pdf))
    assert "Company Zero Pay" in text and "Company0" not in text
    # "Backend Engineer," is the candidate's own glyphs, never redrawn.
    assert line_at(result.pdf, "Backend Engineer,").x0 == pytest.approx(
        line_at(source, "Backend Engineer,").x0, abs=0.1
    )


def test_pdf_name_in_the_header_can_be_changed():
    result = edit_pdf_in_place(
        single_column(),
        [
            change(
                section="header",
                action="replace_text",
                original_text="Asha Rao",
                content="Asha Rani Rao",
            )
        ],
    )
    assert result.fallback_ids == []
    page = fitz.open(stream=result.pdf, filetype="pdf")[0]
    row = line_at(result.pdf, "Rani Rao")
    drawn = page.get_text("text", clip=fitz.Rect(40, row.y0 - 1, 560, row.y1 + 1))
    assert " ".join(drawn.split()) == "Asha Rani Rao"


def test_pdf_removed_bullet_closes_its_line_only():
    source = single_column()
    result = edit_pdf_in_place(
        source,
        [
            change(
                section="work_experience",
                action="remove_text",
                original_text="Built REST APIs in FastAPI for team 0 item 1.",
                content="",
            )
        ],
    )
    assert result.fallback_ids == []
    assert "team 0 item 1" not in " ".join(parsed_lines(result.pdf))
    # The next entry moves up by exactly one bullet line (13pt): the gap
    # before it stays as it was.
    moved = line_at(source, "Company1 Pay").y0 - line_at(result.pdf, "Company1 Pay").y0
    assert moved == pytest.approx(13, abs=0.5)


def test_pdf_removed_skill_takes_its_separator():
    for skill, expected in (
        ("FastAPI", "Python, PostgreSQL, Redis"),
        ("Redis", "Python, FastAPI, PostgreSQL"),
    ):
        result = edit_pdf_in_place(
            single_column(),
            [
                change(
                    section="skills",
                    action="remove_text",
                    original_text=skill,
                    content="",
                )
            ],
        )
        assert result.fallback_ids == []
        page = fitz.open(stream=result.pdf, filetype="pdf")[0]
        row = line_at(result.pdf, "Python,")
        # The whole skills row as drawn, left to right.
        skills_line = page.get_text(
            "text", clip=fitz.Rect(40, row.y0 - 1, 560, row.y1 + 1)
        )
        assert " ".join(skills_line.split()) == expected


def test_pdf_change_everywhere_covers_every_section():
    result = edit_pdf_in_place(
        single_column(),
        [
            change(
                section="work_experience",
                action="replace_text",
                original_text="FastAPI",
                content="Fast API",
                all_occurrences=True,
            )
        ],
    )
    assert result.fallback_ids == []
    text = " ".join(parsed_lines(result.pdf))
    assert "FastAPI" not in text and text.count("Fast API") == 5


# --- the candidate's own DOCX --------------------------------------------------


def test_docx_edits_keep_run_formatting_and_remove_whole_bullets(tmp_path):
    document = Document()
    document.add_paragraph("Asha Rao")
    document.add_paragraph("SKILLS")
    document.add_paragraph("Python, Docker, SQL")
    document.add_paragraph("EXPERIENCE")
    paragraph = document.add_paragraph()
    paragraph.add_run("PontisOne").bold = True
    paragraph.add_run(" Pvt Ltd | 2020 - 2023")
    document.add_paragraph("Built APIs at PontisOne", style="List Bullet")
    document.add_paragraph("Led the release train", style="List Bullet")
    source = tmp_path / "resume.docx"
    document.save(source)
    edits = [
        change(
            section="header",
            action="replace_text",
            original_text="Asha Rao",
            content="Asha Rani Rao",
        ),
        change(
            section="skills", action="remove_text", original_text="Docker", content=""
        ),
        change(
            section="work_experience",
            action="replace_text",
            original_text="PontisOne Pvt Ltd",
            content="Pontis One Pvt Ltd",
        ),
        change(
            section="work_experience",
            action="remove_text",
            original_text="Led the release train",
            content="",
        ),
    ]
    apply_docx_changes(source, tmp_path / "out.docx", edits)
    out = Document(tmp_path / "out.docx")
    texts = [p.text for p in out.paragraphs]
    assert texts == [
        "Asha Rani Rao",
        "SKILLS",
        "Python, SQL",
        "EXPERIENCE",
        "Pontis One Pvt Ltd | 2020 - 2023",
        "Built APIs at PontisOne",
    ]
    company = out.paragraphs[4].runs
    assert (company[0].text, company[0].bold) == ("Pontis One", True)
    assert company[1].text == " Pvt Ltd | 2020 - 2023"


# --- the chat route ------------------------------------------------------------


def _reply(message, changes=(), undo=None):
    return {
        "message": message,
        "question": None,
        "document_changes": list(changes),
        "undo": undo or {"scope": "none", "text": None},
    }


def _raw(**fields):
    return {
        "section": "work_experience",
        "action": "replace_text",
        "target_entry_identifier": None,
        "original_text": None,
        "content": "",
        "candidate_evidence": "",
        "direct": True,
        "all_occurrences": False,
        **fields,
    }


@pytest.mark.asyncio
async def test_route_applies_a_direct_edit_without_approval(chat_env):  # noqa: F811
    _store, _calls, replies = chat_env
    replies.append(
        _reply("Sure.", [_raw(original_text="Acme Pay", content="Acme Payments")])
    )
    request = router.ResumeChatRequest(
        message="rename Acme Pay to Acme Payments", resume=RESUME
    )

    result = await router.resume_chat("cand", "rec", request)

    [edit] = result["document_changes"]
    assert result["direct_change_ids"] == [edit["change_id"]]
    assert result["approval_required"] is False
    # "Pay" is a whole word only once ("payments" is another word), so only
    # the changed word is rewritten; "Acme" is never touched.
    assert (edit["original_text"], edit["content"]) == ("Pay", "Payments")
    # The reply names the words as the candidate knows them.
    assert result["message"].startswith(
        'Done, I changed "Acme Pay" to "Acme Payments".'
    )
    assert result["resume_changes"]["work_experience"][0]["company"] == "Acme Payments"


@pytest.mark.asyncio
async def test_a_skill_the_candidate_names_is_added_and_eve_asks_the_role(
    chat_env,  # noqa: F811
):
    _store, _calls, replies = chat_env
    replies.append(
        _reply(
            "Added Kafka.",
            [_raw(section="skills", action="add_skill", content="Kafka")],
        )
    )
    request = router.ResumeChatRequest(message="add kafka to my skills", resume=RESUME)

    result = await router.resume_chat("cand", "rec", request)

    # Asked to add it: the skill and a line for it under the role, at once.
    skill, line = result["document_changes"]
    assert (skill["action"], line["action"], line["target_entry"]) == (
        "add_skill",
        "add_detail",
        0,
    )
    assert result["direct_change_ids"] == [skill["change_id"], line["change_id"]]
    assert result["approval_required"] is False
    assert "Did you use Kafka" not in result["message"]


@pytest.mark.asyncio
async def test_a_reply_that_does_not_name_the_edit_gets_the_app_words(
    chat_env,  # noqa: F811
):
    _store, _calls, replies = chat_env
    replies.append(
        _reply(
            "Sure thing!",
            [_raw(section="skills", action="add_skill", content="Kafka")],
        )
    )
    request = router.ResumeChatRequest(message="add kafka to my skills", resume=RESUME)

    result = await router.resume_chat("cand", "rec", request)

    assert result["message"] == (
        "Done, I added Kafka to your skills; added"
        f' "{chat.skill_line_fallback("Kafka")}" under Acme Pay. Next up: Kubernetes.'
        " Have you used it in Backend Engineer at Acme Pay?"
    )


@pytest.mark.asyncio
async def test_a_skill_eve_suggests_still_needs_a_yes(chat_env):  # noqa: F811
    _store, _calls, replies = chat_env
    replies.append(
        _reply(
            "Add Kafka? Did you use Kafka at Acme Pay?",
            [
                _raw(
                    section="skills",
                    action="add_skill",
                    content="Kafka",
                    candidate_evidence="what else is missing",
                )
            ],
        )
    )
    request = router.ResumeChatRequest(message="what else is missing?", resume=RESUME)

    result = await router.resume_chat("cand", "rec", request)

    # Eve's own suggestion: shown as a card for the candidate to approve.
    assert len(result["document_changes"]) == 1
    assert result["direct_change_ids"] == []
    assert result["approval_required"] is True


@pytest.mark.asyncio
async def test_route_undo_lets_the_candidate_pick_then_takes_them_back(  # noqa: F811
    chat_env,  # noqa: F811
):
    _store, calls, replies = chat_env
    added = [
        {
            "change_id": str(uuid.uuid4()),
            "section": "skills",
            "action": "add_skill",
            "content": "Docker",
        },
        {
            "change_id": str(uuid.uuid4()),
            "section": "skills",
            "action": "add_skill",
            "content": "Kubernetes",
        },
    ]
    replies.append(_reply("Undone.", undo={"scope": "last", "text": None}))
    draft = {**RESUME, "document_changes": added}

    asked = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="undo that", resume=draft)
    )

    # Nothing comes off yet: Eve lists the changes, newest first, and ticks
    # the one "undo that" means.
    assert asked["undo_change_ids"] == []
    assert asked["message"] == chat.UNDO_QUESTION
    assert asked["undo_options"] == [
        {"change_id": added[1]["change_id"], "label": "Added Kubernetes to your"
         " skills", "checked": True},
        {"change_id": added[0]["change_id"], "label": "Added Docker to your skills",
         "checked": False},
    ]

    picked = [item["change_id"] for item in added]
    done = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="Undo the 2 changes I picked",
            resume=draft,
            undo_change_ids=[*picked, "not-this-jobs-change"],
        ),
    )

    assert done["undo_change_ids"] == picked
    assert done["message"] == "Undone: I took back 2 changes. What would you like next?"
    assert len(calls) == 1  # the ticked undo needs no model call


@pytest.mark.asyncio
async def test_route_says_so_when_there_is_nothing_to_undo(chat_env):  # noqa: F811
    _store, _calls, replies = chat_env
    replies.append(_reply("Undone.", undo={"scope": "last", "text": None}))
    request = router.ResumeChatRequest(message="undo", resume=RESUME)

    result = await router.resume_chat("cand", "rec", request)

    assert result["undo_change_ids"] == []
    assert result["message"] == router._NOTHING_TO_UNDO_MESSAGE


@pytest.mark.asyncio
async def test_route_reports_an_edit_target_it_cannot_find(chat_env):  # noqa: F811
    _store, _calls, replies = chat_env
    replies.append(
        _reply("Done.", [_raw(original_text="Globex Corp", content="Globex")])
    )
    request = router.ResumeChatRequest(
        message="rename Globex Corp to Globex", resume=RESUME
    )

    result = await router.resume_chat("cand", "rec", request)

    assert result["document_changes"] == []
    # Eve names the words she looked for and asks which line is meant.
    assert result["message"] == (
        'I couldn\'t find "Globex Corp" on your resume, so nothing changed.'
        " Which line do you mean? You can copy a few words of it."
    )


def test_draft_accepts_a_removal_without_content():
    [item] = router._draft_changes(
        [
            {
                "change_id": str(uuid.uuid4()),
                "section": "skills",
                "action": "remove_text",
                "original_text": "Docker",
                "content": "",
                "candidate_evidence": "remove docker",
                "requires_approval": True,
            }
        ]
    )
    assert item["action"] == "remove_text"


def test_replacing_with_nothing_is_a_removal():
    [change] = chat.finalize_changes(
        [_raw(section="header", original_text="Asha Rao", content="")],
        RESUME,
        "remove my name Asha Rao",
        set(),
        document_text="Asha Rao\nBackend Engineer",
        latest_message="remove my name",
    )

    assert change["action"] == "remove_text" and change["original_text"] == "Asha Rao"

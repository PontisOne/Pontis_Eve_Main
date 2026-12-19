"""Fix My Resume knows every part of the resume: the section view, the
"Edit on resume" boxes and Eve's context all come from the resume map."""

from __future__ import annotations

import fitz

from app.documents.pdf_inplace_editor import edit_pdf_in_place
from app.documents.resume_map import page_boxes
from app.resume_fix.chat_service import direct_edit_message, hold_risky_removals
from app.resume_fix.outline_service import resume_map_context, resume_parts
from tests.resume_corpus import real_world_quirks
from tests.test_pdf_inplace_editor import change


def _quirks(tmp_path):
    path = tmp_path / "resume.pdf"
    path.write_bytes(real_world_quirks().data)
    return path


def test_parts_list_personal_info_and_whole_skills(tmp_path):
    parts = resume_parts(_quirks(tmp_path), [])

    assert [(f["kind"], f["text"]) for f in parts["header"]] == [
        ("name", "PRIYA NAIR"),
        ("location", "Kochi, Kerala"),
        ("email", "priya.nair@mail.com"),
        ("phone", "+91 99887 66554"),
        ("link", "priya-nair.netlify.app"),
    ]
    assert [f["risky"] for f in parts["header"]] == [True, False, True, True, False]
    skills = [(s["group"], s["label"]) for s in parts["skills"]]
    # Brackets and wrapped lines never split a skill.
    assert ("AI & LLM", "OpenAI API") in skills
    assert ("Working Knowledge", "AWS (EC2, S3, IAM)") in skills
    assert ("Working Knowledge", "Basic REST API development") in skills


def test_a_wrapped_skill_is_removed_from_the_file_and_the_view(tmp_path):
    path = _quirks(tmp_path)
    node = next(
        s for s in resume_parts(path, [])["skills"] if s["label"] == "OpenAI API"
    )
    removal = change(
        section="skills",
        action="remove_text",
        original_text="OpenAI API",
        content="",
        item_key=node["item_key"],
    )

    result = edit_pdf_in_place(path.read_bytes(), [removal])

    assert result.fallback_ids == []
    text = fitz.open(stream=result.pdf, filetype="pdf")[0].get_text()
    assert "OpenAI" not in text and "Gemini API" in text
    labels = [s["label"] for s in resume_parts(path, [removal])["skills"]]
    assert "OpenAI API" not in labels and "Gemini API" in labels


def test_an_edited_header_field_reads_with_its_change(tmp_path):
    edit = change(
        section="document",
        action="replace_text",
        original_text="priya.nair@mail.com",
        content="priya@nair.dev",
    )

    header = resume_parts(_quirks(tmp_path), [edit])["header"]

    assert ("email", "priya@nair.dev") in [(f["kind"], f["text"]) for f in header]


def test_boxes_sit_on_every_part_of_the_shown_page():
    sample = real_world_quirks()
    boxes = page_boxes(sample.data)[0]
    page = fitz.open(stream=sample.data, filetype="pdf")[0]

    kinds = {box["kind"] for box in boxes}
    assert {"name", "email", "phone", "section", "entry", "bullet", "skill"} <= kinds
    for box in boxes:
        x0, y0, x1, y1 = box["bbox"]
        assert 0 <= x0 < x1 <= page.rect.width and 0 <= y0 < y1 <= page.rect.height
        found = page.get_textbox(fitz.Rect(x0 - 1, y0 - 1, x1 + 1, y1 + 1))
        # The box holds the words it names (a wrapped part over two lines).
        assert box["text"].split()[0] in found
    roles = [box["label"] for box in boxes if box["kind"] == "entry"]
    assert roles[:2] == [
        "Acme Pay, Backend Engineer",
        "Freelance, N8N Workflow Developer",
    ]


def test_eve_context_names_every_part(tmp_path):
    context = resume_map_context(_quirks(tmp_path))

    assert context["header"][0] == {"kind": "name", "text": "PRIYA NAIR"}
    experience = next(
        s for s in context["sections"] if s["section"] == "work_experience"
    )
    assert [e["label"] for e in experience["entries"]] == [
        "Acme Pay, Backend Engineer",
        "Freelance, N8N Workflow Developer",
    ]
    assert experience["entries"][0]["lines"][1].startswith("Built the payments ledger")
    skills = next(s for s in context["sections"] if s["section"] == "skills")
    assert "OpenAI API" in skills["skills"]


HEADER = [
    {"kind": "name", "text": "Priya Nair"},
    {"kind": "email", "text": "priya@mail.com"},
    {"kind": "location", "text": "Kochi, Kerala"},
]


def _remove(text):
    return {
        "action": "remove_text",
        "original_text": text,
        "content": "",
        "direct": True,
    }


def test_removing_the_name_waits_for_a_yes():
    kept, question = hold_risky_removals(
        [_remove("Priya Nair")], HEADER, "Sure, what next?", "remove my name"
    )

    assert kept == []
    assert question is not None and '("Priya Nair")' in question


def test_a_yes_to_the_question_removes_the_name():
    asked = 'Just checking: remove your name ("Priya Nair") from this resume?'

    kept, question = hold_risky_removals(
        [_remove("Priya Nair")], HEADER, asked, "yes, remove it"
    )

    assert kept == [_remove("Priya Nair")] and question is None


def test_a_yes_to_something_else_does_not_remove_the_email():
    kept, question = hold_risky_removals(
        [_remove("priya@mail.com")],
        HEADER,
        'Remove your name ("Priya Nair")?',
        "yes",
    )

    assert kept == [] and question is not None and "your email" in question


def test_other_edits_go_through_at_once():
    edits = [_remove("Kochi, Kerala"), _remove("Docker")]

    kept, question = hold_risky_removals(edits, HEADER, "", "remove those")

    assert kept == edits and question is None


def test_direct_edit_reply_reads_like_a_person():
    assert direct_edit_message('removed "SQL"', None) == (
        'Done, I removed "SQL". You can undo it anytime. What else should we change?'
    )
    asked = direct_edit_message("added Kafka to your skills", "Did you use it?")
    assert asked == "Done, I added Kafka to your skills. Did you use it?"


# --- what the live model got wrong, kept fixed ------------------------------


def test_a_reply_cut_off_mid_change_keeps_what_was_written():
    from app.resume_fix.chat_service import _parse_json_object

    raw = (
        '{"message": "Done.", "question": null, "document_changes": [{"section": '
        '"skills", "action": "remove_text", "target_entry_identifier": null, '
        '"original_text": "AWS (EC2, S3, IAM)", "content": "", "candidate_evidence":'
        ' "remove AWS", "direct": true' + "\n  " * 400
    )

    payload = _parse_json_object(raw)

    [change] = payload["document_changes"]
    assert change["original_text"] == "AWS (EC2, S3, IAM)" and change["direct"] is True


def test_a_word_cut_in_half_is_never_kept():
    from app.resume_fix.chat_service import _parse_json_object

    payload = _parse_json_object(
        '{"message": "Hi", "document_changes": [{"section": "skills", "content": "Ka'
    )

    assert payload["document_changes"] == [{"section": "skills"}]


def test_a_combined_role_label_finds_its_role():
    from app.resume_fix.chat_service import find_entry_index

    roles = [
        {"company": "Acme Pay", "title": "Backend Engineer"},
        {"company": "Freelance", "title": "N8N Workflow Developer"},
    ]

    assert find_entry_index(roles, "Acme Pay, Backend Engineer") == 0
    assert find_entry_index(roles, "N8N Workflow Developer at Freelance") == 1
    assert find_entry_index(roles, "Globex") is None


def test_a_suggestion_is_never_called_done():
    from app.resume_fix.chat_service import suggestion_message

    line = {
        "action": "add_detail",
        "content": "• Streamed payment events with Kafka.",
        "target_entry_identifier": "Acme Pay",
    }

    message = suggestion_message([line], "Added a line to your Acme Pay role.")

    assert message.startswith('How about this line for your Acme Pay role: "Streamed')
    assert suggestion_message([line], "Want this line?") == "Want this line?"


def test_undo_says_what_came_back():
    from app.resume_fix.chat_service import undo_message

    renamed = {
        "action": "replace_text",
        "original_text": "Freelance",
        "content": "Freelance Consultant",
    }
    assert undo_message([renamed]) == 'Undone: "Freelance" is back as it was.'
    assert undo_message([{"action": "add_skill", "content": "Kafka"}]) == (
        "Undone: Kafka is off your skills again."
    )


def test_an_edit_the_candidate_spelled_out_is_done_at_once():
    from app.resume_fix.chat_service import promote_spelled_out

    removal = {"action": "remove_text", "original_text": "AWS (EC2, S3, IAM)"}
    rewrite = {"action": "replace_text", "original_text": "Pay", "content": "Payments"}
    own = {"action": "replace_text", "original_text": "Built", "content": "Led"}

    promoted = promote_spelled_out(
        [removal, rewrite, own], "remove AWS (EC2, S3, IAM) and rename Pay to Payments"
    )

    assert [c.get("direct") for c in promoted] == [True, True, None]


def test_no_line_is_offered_while_eve_still_asks_what_they_did():
    from app.resume_fix.chat_service import drop_lines_still_asked

    line = {"action": "add_detail", "content": "Used Kafka for payments."}
    skill = {"action": "add_skill", "content": "Kafka"}

    asked = drop_lines_still_asked([line, skill], "What did you use Kafka for?")

    assert asked == [skill]
    assert drop_lines_still_asked([line], "How about this line?") == [line]


def test_a_confirmed_name_removal_is_applied_at_once():
    asked = 'Remove your name ("Priya Nair") from this resume?'
    suggestion = {**_remove("Priya Nair"), "direct": False}

    [kept], question = hold_risky_removals([suggestion], HEADER, asked, "yes")

    assert kept["direct"] is True and question is None


def test_closing_words_change_from_turn_to_turn():
    first = direct_edit_message('removed "SQL"', None, 0)
    second = direct_edit_message('removed "SQL"', None, 1)

    assert first != second and second.startswith('Done, I removed "SQL".')

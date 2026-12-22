"""Fix My Resume Eve adds the skills the candidate asks for: a technical line
under the role they pick (never naming that role or company), and a skill
they have not used only after checking once."""

from __future__ import annotations

import pytest

import app.jobs.router as router
import app.resume_fix.chat_service as chat
from tests.test_resume_fix_chat import chat_env  # noqa: F401 - fixture

ROLES = {
    "name": "Priya Nair",
    "bio": "Backend engineer.",
    "skills": ["Python"],
    "work_experience": [
        {
            "company": "Infoz IT Solutions",
            "title": "AWS DevOps Intern",
            "description": "• Set up CI pipelines.",
        },
        {
            "company": "Acme Pay",
            "title": "Backend Engineer",
            "description": "• Built the payments ledger in Python.",
        },
    ],
    "projects": [],
    "education": [],
    "certifications": [],
}


def _reply(message="Sure.", changes=None):
    return {"message": message, "question": None, "document_changes": changes or []}


def _add_skill(skill):
    return {
        "section": "skills",
        "action": "add_skill",
        "target_entry_identifier": None,
        "original_text": None,
        "content": skill,
        "candidate_evidence": skill,
        "direct": True,
        "all_occurrences": False,
    }


# --- the line under the role ---------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Used Java at Infoz IT Solutions.", None),
        ("Built REST APIs in Java at Infoz IT Solutions.", "Built REST APIs in Java."),
        (
            "Built REST APIs in Java as AWS DevOps Intern at Infoz.",
            "Built REST APIs in Java.",
        ),
        (
            "Developed REST APIs in Java with Spring Boot.",
            "Developed REST APIs in Java with Spring Boot.",
        ),
    ],
)
def test_a_skill_line_never_names_its_role_or_company(line, expected):
    assert chat.strip_place_names(line, ROLES["work_experience"][0], "Java") == expected


def test_the_fallback_line_is_technical_and_names_no_place():
    line = chat.skill_line_fallback("Kafka")
    assert "Kafka" in line and "Infoz" not in line and len(line.split()) <= 15


class _Client:
    def __init__(self, text):
        self.text = text
        self.chat = self
        self.completions = self

    async def create(self, **_kwargs):
        message = type("M", (), {"content": self.text})
        choice = type("C", (), {"message": message})
        return type("R", (), {"choices": [choice]})


@pytest.mark.asyncio
async def test_written_line_drops_the_company_it_names():
    client = _Client("Containerized CI services with Docker at Infoz IT Solutions.")
    line = await chat.write_skill_line(
        client, "m", "Docker", ROLES["work_experience"][0]
    )
    assert line == "Containerized CI services with Docker."


def test_eves_line_after_the_role_question_goes_in_without_the_company():
    asked = (
        "Which role did you use Docker in: AWS DevOps Intern at Infoz IT Solutions"
        " or Backend Engineer at Acme Pay?"
    )
    raw = {
        "section": "work_experience",
        "action": "add_detail",
        "target_entry_identifier": "Infoz IT Solutions",
        "original_text": None,
        "content": "Built Docker images for CI pipelines at Infoz IT Solutions.",
        "candidate_evidence": "infoz",
        "direct": False,
        "all_occurrences": False,
    }
    [line] = chat.finalize_changes(
        [raw], ROLES, "infoz", latest_message="infoz", last_assistant=asked
    )
    assert line["direct"] is True
    assert line["content"] == "Built Docker images for CI pipelines."


# --- a skill the candidate has not used ----------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "add kafka, I have no experience in it",
        "Add Kafka to my skills. I haven't used it",
        "add kafka even though I've never worked with it",
    ],
)
def test_no_experience_is_read_from_their_words(message):
    assert chat.says_no_experience(message)


def test_plain_skill_requests_are_not_no_experience():
    assert not chat.says_no_experience("add kafka to my skills")


@pytest.mark.asyncio
async def test_unused_skill_gets_a_basic_line_in_the_role_they_pick(
    chat_env, monkeypatch  # noqa: F811
):
    store, _calls, replies = chat_env
    replies.append(_reply("Adding Kafka.", [_add_skill("Kafka")]))

    first = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="add Kafka, I have no experience in it", resume=ROLES
        ),
    )
    assert first["document_changes"] == []
    assert "haven't used Kafka yet" in first["message"]
    assert "basic line" in first["message"]

    # The yes adds the skill; Eve then asks where its basic line goes.
    second = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="yes", resume=ROLES)
    )
    [skill] = second["document_changes"]
    assert (skill["action"], skill["content"], skill["direct"]) == (
        "add_skill",
        "Kafka",
        True,
    )
    assert "which role should the basic line for kafka" in second["message"].casefold()

    written = []

    async def write(_client, _model, skill_name, entry, telemetry=None, **options):
        written.append((skill_name, entry["company"], options.get("basic")))
        return "Worked with Kafka to send simple event messages between services."

    monkeypatch.setattr(router, "resume_fix_write_skill_line", write)
    third = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="acme pay", resume={**ROLES, "document_changes": [skill]}
        ),
    )
    assert written == [("Kafka", "Acme Pay", True)]
    [line] = third["document_changes"]  # the skill is already in
    assert (line["action"], line["target_entry"], line["direct"]) == (
        "add_detail",
        1,
        True,
    )


@pytest.mark.asyncio
async def test_skills_only_keeps_the_unused_skill_out_of_roles(chat_env):  # noqa: F811
    store, _calls, replies = chat_env
    replies.append(_reply("Adding Kafka.", [_add_skill("Kafka")]))
    await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="add Kafka, I have no experience in it", resume=ROLES
        ),
    )
    answer = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="skills only", resume=ROLES)
    )
    [skill] = answer["document_changes"]
    assert (skill["action"], skill["content"]) == ("add_skill", "Kafka")
    assert "which role" not in answer["message"].casefold()
    assert chat.unused_skills_from_history(store) == {"kafka"}


@pytest.mark.asyncio
async def test_a_no_leaves_the_unused_skill_off(chat_env):  # noqa: F811
    _store, _calls, replies = chat_env
    replies.append(_reply("Adding Kafka.", [_add_skill("Kafka")]))
    await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="add Kafka, I have no experience in it", resume=ROLES
        ),
    )
    replies.append(_reply("Ok.", [_add_skill("Kafka")]))
    answer = await router.resume_chat(
        "cand", "rec", router.ResumeChatRequest(message="no", resume=ROLES)
    )
    assert answer["document_changes"] == []
    assert "left Kafka off" in answer["message"]


@pytest.mark.asyncio
async def test_unused_skill_is_asked_even_when_eve_proposed_nothing(chat_env):  # noqa: F811
    _store, _calls, replies = chat_env
    replies.append(_reply("You should learn it first.", []))
    first = await router.resume_chat(
        "cand",
        "rec",
        router.ResumeChatRequest(
            message="add Kafka, I have no experience in it", resume=ROLES
        ),
    )
    assert "haven't used Kafka yet" in first["message"]


def test_another_request_after_the_check_is_not_a_no():
    asked = chat.unused_skill_question(["Kafka"])
    assert chat.confirmed_unused_skills("change my name to Priya R", asked) is None
    assert chat.confirmed_unused_skills("no", asked) == ([], ["Kafka"])


def test_the_skill_name_is_read_from_a_lowercase_request():
    kept, question = chat.hold_unused_skills(
        [], "add kafka even though I've never worked with it", ROLES
    )
    assert kept == []
    assert question is not None and "haven't used Kafka yet" in question


def test_a_listed_skill_is_not_asked_about_again():
    _kept, question = chat.hold_unused_skills(
        [], "add Python, I have no experience", ROLES
    )
    assert question is None

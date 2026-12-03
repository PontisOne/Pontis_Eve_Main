"""Pure Chat topic, context, validation, and response logic."""
import hashlib
import re
from typing import Any

def _clean_str(value: Any) -> str:
    return " ".join(str(value).split()) if value is not None else ""

def _stable_intake_topic(question: str) -> str:
    q = _clean_str(question).lower()
    rules = (
        ("notice_period", ("notice period", "available to start", "availability")),
        (
            "employment_types",
            (
                "employment type",
                "kind of employment",
                "full-time",
                "full time",
                "part-time",
                "part time",
                "contract",
                "freelance",
            ),
        ),
        (
            "willing_to_relocate",
            (
                "relocat",
                "move for a job",
                "outside your current city",
                "different city",
            ),
        ),
        (
            "open_to_opportunities",
            (
                "open to new opportun",
                "open to opportunities",
                "looking for work",
                "seeking opportunities",
            ),
        ),
        (
            "preferred_locations",
            ("preferred location", "where do you want to work", "cities", "locations"),
        ),
        ("current_company", ("current company", "company do you work", "employer")),
        (
            "current_role",
            (
                "current role",
                "current position",
                "role are you currently",
                "working as",
                "job title",
            ),
        ),
        (
            "experience_years",
            ("years of experience", "professional experience", "total experience"),
        ),
        ("skills", ("skills", "technologies", "tools", "frameworks")),
        (
            "preferred_roles",
            ("role would you", "role are you looking", "move into next", "target role"),
        ),
        ("remote_preference", ("remote", "hybrid", "on-site", "onsite")),
        ("expected_salary", ("salary", "compensation")),
        ("education", ("education", "degree", "university", "college")),
        ("certifications", ("certification", "certificate")),
        ("projects", ("project", "responsibilities")),
    )
    for topic, needles in rules:
        if any(needle in q for needle in needles):
            return topic
    return "conversation_" + hashlib.sha256(q.encode()).hexdigest()[:16]

def _split_update_list(text: str) -> list[str]:
    """Split a natural-language list into normalized items."""
    if not isinstance(text, str):
        return []
    cleaned = text.strip().strip(".,;: ")
    if not cleaned:
        return []
    cleaned = re.sub(r"\s+(?:and|or|&)\s+", ", ", cleaned, flags=re.IGNORECASE)
    parts = [part.strip(" .;:") for part in re.split(r"[,/|]", cleaned)]
    return [part for part in parts if part]

def _authoritative_chat_topic(
    history: list[dict],
    voice_resume: dict | None = None,
) -> str | None:
    """Return the topic of the newest unanswered assistant question.

    This is intentionally resolved before any broad LLM extraction.  Persisted
    intake state is authoritative when present; the latest assistant question
    in the request is the fallback for ordinary chat.  Old ledger/missing-field
    values are planning hints and must not rebind a newer answer.
    """
    for message in reversed(history[:-1]):
        if message.get("role") != "assistant":
            continue
        question = _clean_str(message.get("content"))
        if "?" in question:
            return _stable_intake_topic(question)
    if voice_resume:
        current = _clean_str(voice_resume.get("current_question"))
        if current:
            return _stable_intake_topic(current)
    return None

def _route_authoritative_chat_answer(topic: str | None, answer: str) -> dict | None:
    """Constrain an answer that belongs to an active intake question."""
    value = _clean_str(answer).strip(" .;:")
    if not topic or not value:
        return None
    if topic == "certifications":
        # A certification is a credential even when its name contains a role
        # word (Architect, Engineer, Developer, Professional, ...).  Never
        # let generic role extraction reinterpret this answer as employment.
        return {"certifications": _split_update_list(value) or [value]}
    if topic == "willing_to_relocate":
        if re.search(
            r"\b(?:yes|yeah|yep|sure|absolutely|of course|i am|open to)\b", value, re.I
        ):
            return {"willing_to_relocate": True}
        if re.search(
            r"\b(?:no|nope|not|cannot|can't|unable|rather not)\b", value, re.I
        ):
            return {"willing_to_relocate": False}
    return None

def _certification_question(history: list[dict]) -> str | None:
    """Return the active certification question used to bind an answer."""
    for message in reversed(history[:-1]):
        if message.get("role") != "assistant":
            continue
        content = _clean_str(message.get("content"))
        if "?" in content and _stable_intake_topic(content) == "certifications":
            return content
    return None

def _skills_question(history: list[dict]) -> str | None:
    """Return the active skills question used to bind an answer."""
    for message in reversed(history[:-1]):
        if message.get("role") != "assistant":
            continue
        content = _clean_str(message.get("content"))
        if "?" in content and _stable_intake_topic(content) == "skills":
            return content
    return None

def _education_question(history: list[dict]) -> str | None:
    """Return the active education question used to bind an answer."""
    for message in reversed(history[:-1]):
        if message.get("role") != "assistant":
            continue
        content = _clean_str(message.get("content"))
        if "?" in content and _stable_intake_topic(content) == "education":
            return content
    return None

def _validate_profile_question_reply(reply: str, eligible_questions: list[dict]) -> str:
    """Block an LLM profile question whose canonical topic is not eligible.

    This is intentionally conservative: normal conversational replies and
    questions that do not map to a canonical intake topic are untouched.
    """
    text = _clean_str(reply)
    if not text or "?" not in text:
        return reply
    eligible_topics = {str(item.get("topic_id") or "") for item in eligible_questions}
    profile_markers = (
        "your profile",
        "tell me about",
        "what is your",
        "what's your",
        "which locations",
        "what kinds of roles",
        "do you have any",
        "how many years",
        "could you share your",
    )
    segments = re.split(r"(?<=[?])\s+", text)
    kept: list[str] = []
    removed_profile_question = False
    for segment in segments:
        topic = _stable_intake_topic(segment)
        lower_segment = segment.lower()
        # Prefer an eligible topic's explicit subject over broad keyword
        # matches (for example, a project question often also contains the
        # word "skills").
        for eligible_topic in eligible_topics:
            if eligible_topic == "projects" and "project" in lower_segment:
                topic = eligible_topic
            elif eligible_topic == "education" and re.search(
                r"\b(education|degree|university|college)\b", lower_segment
            ):
                topic = eligible_topic
            elif eligible_topic == "certifications" and re.search(
                r"\b(certification|certificate)\b", lower_segment
            ):
                topic = eligible_topic
        is_profile_question = "?" in segment and any(
            marker in segment.lower() for marker in profile_markers
        )
        if (
            is_profile_question
            and not topic.startswith("conversation_")
            and topic not in eligible_topics
        ):
            removed_profile_question = True
            prefix_match = re.search(
                r"\b(?:what|which|do you|could you|tell me|how many)\b",
                segment,
                re.IGNORECASE,
            )
            if prefix_match and segment[: prefix_match.start()].strip():
                kept.append(segment[: prefix_match.start()].strip())
            continue
        kept.append(segment)

    if not removed_profile_question:
        return reply
    result = " ".join(part.strip() for part in kept if part.strip()).strip()
    # If the response contained only an ineligible profile question, use one
    # current eligible question, already selected from the authoritative list.
    if not result and eligible_questions:
        question = _clean_str(eligible_questions[0].get("question"))
        if (
            question
            and str(eligible_questions[0].get("topic_id") or "") in eligible_topics
        ):
            return f"To complete your profile, {question}"
    return (
        result
        or "I�ve captured the profile details available so far. Wh"
        "at would you like to explore?"
    )

_CONTRADICTORY_PROFILE_COMPLETION_RE = re.compile(
    r"(?:"
    r"\b100\s*%\s*(?:fully\s+)?complete\b"
    r"|\b(?:your\s+|the\s+)?profile\s+(?:is|should\s+now\s+be|is\s+already)\s+"
    r"(?:already\s+)?(?:fully\s+)?complete\b"
    r"|\bthere\s+(?:are|is)\s+no\s+missing\s+(?:details?|fields?)\b"
    r"|\bno\s+(?:profile\s+)?(?:details?|fields?)\s+(?:are\s+)?missing\b"
    r"|\bnothing(?:\s+else)?\s+is\s+missing\b"
    r")",
    re.IGNORECASE,
)
def _sanitize_profile_completion_claim(reply: str, strength_detail: dict | None) -> str:
    """Replace only completion claims contradicted by authoritative strength data."""
    if not isinstance(reply, str) or not isinstance(strength_detail, dict):
        return reply
    try:
        percent = int(round(float(strength_detail.get("percent"))))
    except (TypeError, ValueError):
        return reply
    if percent >= 90 or not _CONTRADICTORY_PROFILE_COMPLETION_RE.search(reply):
        return reply

    items = (strength_detail.get("ninety_percent_guidance") or {}).get("items") or []
    first_item = next((item for item in items if isinstance(item, dict)), {})
    action = str(first_item.get("action") or "").strip().rstrip(".")
    title = str(first_item.get("title") or "").strip().lower()
    if action:
        next_step = f" A useful next step is to {action[0].lower() + action[1:]}."
    elif title:
        next_step = f" The biggest remaining opportunity is strengthening your {title}."
    else:
        next_step = " Adding stronger project, experience, or career-direction detail can improve it."
    return (
        f"Your core profile details are filled in, but your Profile Strength "
        f"is currently {percent}%. "
        f"It can still be strengthened to reach 90%.{next_step}"
    )

def _replace_generic_profile_update_reply(reply: str, updates: dict | None) -> str:
    """Replace an empty LLM profile heading with a conversational save notice."""
    if not updates or not re.fullmatch(
        r"(?:here(?:'|�)s|here is) the (?:corrected|updated) profile\s*[:.!]?",
        (reply or "").strip(),
        flags=re.IGNORECASE,
    ):
        return reply
    deletions = updates.get("profile_deletions") or {}
    if deletions:
        items = [
            item
            for values in deletions.values()
            for item in (values if isinstance(values, list) else [values])
        ]
        return (
            f"I�m saving the removal of {', '.join(str(item) for item in items)} to your profile now."
            if items
            else "I�m saving that profile update now."
        )
    labels = {
        "location": "location",
        "country": "country",
        "certifications": "certifications",
        "skills": "skills",
        "preferred_locations": "preferred locations",
        "preferred_roles": "target roles",
        "bio": "career summary",
        "education": "education",
        "work_experience": "work experience",
    }
    changed = [labels[field] for field in updates if field in labels]
    if len(changed) == 1:
        field = next(field for field in labels if labels[field] == changed[0])
        value = updates.get(field)
        if (
            field in {"location", "country", "bio"}
            and isinstance(value, str)
            and value.strip()
        ):
            return f"I�m saving your {changed[0]} as {value.strip()} now."
    return f"I�m saving your {', '.join(changed) or 'profile'} update now."

def _validate_chat_profile_updates(
    updates: dict | None,
) -> tuple[dict | None, list[str]]:
    """Keep persistence deterministic and explain malformed profile input plainly."""
    if not updates:
        return updates, []
    clean = dict(updates)
    problems: list[str] = []

    for field, label, required in (
        ("work_experience", "work experience", ("title", "company")),
        ("education", "education", ("degree", "institution")),
    ):
        value = clean.get(field)
        if not isinstance(value, list):
            continue
        valid = []
        for item in value:
            if not isinstance(item, dict):
                problems.append(
                    f"For {label}, please provide the details as normal text."
                )
                continue
            missing = [
                name.replace("_", " ")
                for name in required
                if not str(item.get(name) or "").strip()
            ]
            if missing:
                problems.append(
                    f"For {label}, please include the {', '.join(missing)}."
                )
            else:
                valid.append(item)
        if valid:
            clean[field] = valid
        else:
            clean.pop(field, None)

    for field, label in (
        ("skills", "skills"),
        ("certifications", "certifications"),
        ("preferred_roles", "target roles"),
    ):
        value = clean.get(field)
        if value is None:
            continue
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item.strip() for item in value
        ):
            problems.append(
                f"Please provide your {label} as one or more names, such as �Python� or �Project Manager�."
            )
            clean.pop(field, None)

    return (clean or None), problems

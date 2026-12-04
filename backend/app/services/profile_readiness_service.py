"""Profile completeness, readiness, and authoritative intake-question policy."""

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Awaitable, Callable


_TOPIC_RULES = (
    ("notice_period", ("notice period", "available to start", "availability")),
    ("employment_types", ("employment type", "kind of employment", "full-time", "full time", "part-time", "part time", "contract", "freelance")),
    ("willing_to_relocate", ("relocat", "move for a job", "outside your current city", "different city")),
    ("open_to_opportunities", ("open to new opportun", "open to opportunities", "looking for work", "seeking opportunities")),
    ("preferred_locations", ("preferred location", "where do you want to work", "cities", "locations")),
    ("current_company", ("current company", "company do you work", "employer")),
    ("current_role", ("current role", "current position", "role are you currently", "working as", "job title")),
    ("experience_years", ("years of experience", "professional experience", "total experience")),
    ("skills", ("skills", "technologies", "tools", "frameworks")),
    ("preferred_roles", ("role would you", "role are you looking", "move into next", "target role")),
    ("remote_preference", ("remote", "hybrid", "on-site", "onsite")),
    ("expected_salary", ("salary", "compensation")),
    ("education", ("education", "degree", "university", "college")),
    ("certifications", ("certification", "certificate")),
    ("projects", ("project", "responsibilities")),
)

DEFAULT_TOPIC_QUESTIONS = {
    "name": "What name would you like employers to use?",
    "location": "Where are you currently located?",
    "bio": "How would you briefly describe your professional background?",
    "current_role": "What's your current job title and industry?",
    "experience_years": "How many years of professional experience do you have?",
    "skills": "What are your strongest professional and technical skills?",
    "work_experience": "Could you share your work experience, including your roles, companies, and dates?",
    "preferred_roles": "What kinds of roles are you looking for?",
    "preferred_locations": "Which locations would you prefer to work in?",
    "remote_preference": "Do you prefer remote, hybrid, on-site, or flexible work?",
    "preferred_industries": "Which industries would you like to work in?",
    "employment_types": "Are you looking for full-time, part-time, contract, or freelance work?",
    "willing_to_relocate": "Are you open to relocating for the right opportunity?",
    "open_to_opportunities": "Are you currently open to new opportunities?",
    "notice_period": "What is your notice period or when could you start?",
    "expected_salary": "What salary range are you targeting?",
    "education": "What's your highest level of education?",
    "certifications": "Do you have any professional certifications?",
    "projects": "Tell me about a project that best demonstrates your skills?",
}

_CONTRADICTORY_PROFILE_COMPLETION_RE = re.compile(
    r"(?:\b100\s*%\s*(?:fully\s+)?complete\b|\b(?:your\s+|the\s+)?profile\s+(?:is|should\s+now\s+be|is\s+already)\s+(?:already\s+)?(?:fully\s+)?complete\b|\bthere\s+(?:are|is)\s+no\s+missing\s+(?:details?|fields?)\b|\bno\s+(?:profile\s+)?(?:details?|fields?)\s+(?:are\s+)?missing\b|\bnothing(?:\s+else)?\s+is\s+missing\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ProfileReadinessDependencies:
    clean_str: Callable[[Any], str]
    parse_raw_data: Callable[[Any], dict]
    normalize_profile_text: Callable[[Any], str]
    get_canonical_preferences: Callable[[dict, dict | None], dict]
    classify_preferences: Callable[[Any, Any, dict], dict]
    detect_employment_gap: Callable[[dict], dict | None]
    employment_gap_answered: Callable[[dict], dict | None]
    load_intake_ledger: Callable[[str], Awaitable[list[dict]]]
    session_local: Callable[[], Any]
    sql_text: Callable[[str], Any]
    voice_turn_pairs: Callable[[list[dict], str], tuple[list[dict], Any]]
    logger: Any
    topic_questions: dict[str, str]
    topic_priority: tuple[str, ...]


def stable_intake_topic(question: str, clean_str: Callable[[Any], str]) -> str:
    q = clean_str(question).lower()
    for topic, needles in _TOPIC_RULES:
        if any(needle in q for needle in needles):
            return topic
    return "conversation_" + hashlib.sha256(q.encode()).hexdigest()[:16]


def authoritative_chat_topic(history: list[dict], voice_resume: dict | None, clean_str: Callable[[Any], str]) -> str | None:
    for message in reversed(history[:-1]):
        if message.get("role") != "assistant":
            continue
        question = clean_str(message.get("content"))
        if "?" in question:
            return stable_intake_topic(question, clean_str)
    if voice_resume:
        current = clean_str(voice_resume.get("current_question"))
        if current:
            return stable_intake_topic(current, clean_str)
    return None


def build_profile_context(profile: dict, dependencies: ProfileReadinessDependencies) -> tuple[str, list[str]]:
    lines: list[str] = []
    missing: list[str] = []

    def add(label: str, value: Any, *, required: bool = False) -> None:
        if value and (not isinstance(value, list) or value):
            lines.append(f"- {label}: {value}")
        elif required:
            missing.append(label)

    add("Name", profile.get("name"), required=True)
    add("Email", profile.get("email"))
    add("Phone", profile.get("phone"))
    add("Headline / Current Role", profile.get("headline") or profile.get("current_role"), required=True)
    add("Location", profile.get("location"), required=True)
    add("Bio/Summary", profile.get("bio") or profile.get("summary"), required=True)
    add("Experience Years", profile.get("experience_years"), required=True)
    add("Skills", profile.get("keySkills") or profile.get("skills"), required=True)
    add("Work Experience", profile.get("experience") or profile.get("work_experience"), required=True)
    add("Education", profile.get("education"))
    lines.append(f"- Resume status: {'Available' if profile.get('parsing_status') == 'completed' else 'Not available'}")

    raw_data = profile.get("raw_data") or {}
    if isinstance(raw_data, str):
        try:
            raw_data = json.loads(raw_data)
        except Exception:
            raw_data = {}
    add("Preferred Roles", profile.get("preferred_roles") or raw_data.get("preferred_roles"), required=True)
    add("Availability", profile.get("availability") or raw_data.get("availability"), required=True)
    add("Notice Period", raw_data.get("notice_period"))
    add("Certifications", raw_data.get("certifications"))
    add("Salary Expectation", raw_data.get("salary_expectation"))
    add("Work Type Preference", raw_data.get("work_type_preference"))
    add("Career Goals", raw_data.get("career_goals"))
    add("Location Preferences", raw_data.get("location_preferences"))
    add("Target Industries", raw_data.get("target_industries"))

    gap = dependencies.detect_employment_gap(profile)
    if gap:
        lines.append(f"- Employment gap to clarify: {gap['question']}")
        missing.append("Employment gap explanation")
    else:
        explained = dependencies.employment_gap_answered(profile)
        if explained:
            lines.append(f"- Employment gap explained: {explained['answer']}")
    return "\n".join(lines) if lines else "No profile data yet.", missing


def validate_profile_question_reply(reply: str, eligible_questions: list[dict], dependencies: ProfileReadinessDependencies) -> str:
    text = dependencies.clean_str(reply)
    if not text or "?" not in text:
        return reply
    eligible_topics = {str(item.get("topic_id") or "") for item in eligible_questions}
    markers = ("your profile", "tell me about", "what is your", "what's your", "which locations", "what kinds of roles", "do you have any", "how many years", "could you share your")
    kept: list[str] = []
    removed = False
    for segment in re.split(r"(?<=[?])\s+", text):
        topic = stable_intake_topic(segment, dependencies.clean_str)
        lower = segment.lower()
        for eligible in eligible_topics:
            if eligible == "projects" and "project" in lower:
                topic = eligible
            elif eligible == "education" and re.search(r"\b(education|degree|university|college)\b", lower):
                topic = eligible
            elif eligible == "certifications" and re.search(r"\b(certification|certificate)\b", lower):
                topic = eligible
        is_profile_question = "?" in segment and any(marker in lower for marker in markers)
        if is_profile_question and not topic.startswith("conversation_") and topic not in eligible_topics:
            removed = True
            prefix = re.search(r"\b(?:what|which|do you|could you|tell me|how many)\b", segment, re.IGNORECASE)
            if prefix and segment[:prefix.start()].strip():
                kept.append(segment[:prefix.start()].strip())
            continue
        kept.append(segment)
    if not removed:
        return reply
    result = " ".join(part.strip() for part in kept if part.strip()).strip()
    if not result and eligible_questions:
        question = dependencies.clean_str(eligible_questions[0].get("question"))
        if question and str(eligible_questions[0].get("topic_id") or "") in eligible_topics:
            return f"To complete your profile, {question}"
    return result or "I've captured the profile details available so far. What would you like to explore?"


def sanitize_profile_completion_claim(reply: str, strength_detail: dict | None) -> str:
    if not isinstance(reply, str) or not isinstance(strength_detail, dict):
        return reply
    try:
        percent = int(round(float(strength_detail.get("percent"))))
    except (TypeError, ValueError):
        return reply
    if percent >= 90 or not _CONTRADICTORY_PROFILE_COMPLETION_RE.search(reply):
        return reply
    items = (strength_detail.get("ninety_percent_guidance") or {}).get("items") or []
    first = next((item for item in items if isinstance(item, dict)), {})
    action = str(first.get("action") or "").strip().rstrip(".")
    title = str(first.get("title") or "").strip().lower()
    if action:
        next_step = f" A useful next step is to {action[0].lower() + action[1:]}."
    elif title:
        next_step = f" The biggest remaining opportunity is strengthening your {title}."
    else:
        next_step = " Adding stronger project, experience, or career-direction detail can improve it."
    return f"Your core profile details are filled in, but your Profile Strength is currently {percent}%. It can still be strengthened to reach 90%.{next_step}"


async def build_authoritative_missing_questions(candidate: dict, prefs_row: dict | None, dependencies: ProfileReadinessDependencies) -> list[dict]:
    candidate_id = str(candidate.get("id") or candidate.get("candidate_id") or "")
    raw = dependencies.parse_raw_data(candidate.get("raw_data"))
    parsed = dependencies.parse_raw_data(candidate.get("parsed_resume_json"))
    resume_text = dependencies.normalize_profile_text(candidate.get("resume_text") or candidate.get("parsed_resume_text") or "").lower()
    voice_resume = dependencies.parse_raw_data(raw.get("voice_intake"))
    evidence: set[str] = set()
    markers = {
        "education": r"\b(education|academic background|university|college|bachelor|master|b\.tech|m\.tech|ph\.d)\b",
        "projects": r"\b(projects?|portfolio|selected work)\b",
        "certifications": r"\b(certifications?|certified|credentials?|licenses?)\b",
        "skills": r"\b(skills?|technologies|technical stack|proficienc(?:y|ies))\b",
    }
    for topic, pattern in markers.items():
        if re.search(pattern, resume_text):
            evidence.add(topic)
    for turn in voice_resume.get("completed_turns") or []:
        if dependencies.clean_str(turn.get("answer")):
            evidence.add(stable_intake_topic(dependencies.clean_str(turn.get("question")), dependencies.clean_str))
    if candidate_id:
        try:
            async with dependencies.session_local() as db:
                rows = await db.execute(dependencies.sql_text("""SELECT transcript FROM candidate_voice_intakes WHERE candidate_id = :cid AND transcript IS NOT NULL AND transcript <> '' ORDER BY created_at DESC LIMIT 20"""), {"cid": candidate_id})
                for row in rows.mappings().all():
                    transcript = dependencies.clean_str(row.get("transcript"))
                    if transcript:
                        turns, _ = dependencies.voice_turn_pairs([], transcript)
                        for turn in turns:
                            if dependencies.clean_str(turn.get("answer")):
                                evidence.add(stable_intake_topic(dependencies.clean_str(turn.get("question")), dependencies.clean_str))
        except Exception as exc:
            dependencies.logger.warning("[intake-transcript] could not inspect candidate=%s: %s", candidate_id, exc)
    preferences = dependencies.get_canonical_preferences(candidate, prefs_row)
    preferences = dependencies.classify_preferences(preferences.get("preferred_roles"), preferences.get("employment_types"), preferences)
    try:
        ledger = await dependencies.load_intake_ledger(candidate_id) if candidate_id else []
    except Exception as exc:
        dependencies.logger.warning("[intake-ledger] could not load candidate=%s: %s", candidate_id, exc)
        ledger = []
    ledger_by_topic = {item.get("topic_id"): item for item in ledger}
    def first_value(*items):
        return next((item for item in items if item not in (None, "", [])), None)
    values = {
        "name": first_value(candidate.get("name"), parsed.get("name")), "location": first_value(candidate.get("location"), raw.get("location"), parsed.get("location")),
        "bio": first_value(candidate.get("summary"), candidate.get("bio"), raw.get("bio"), parsed.get("summary"), parsed.get("bio")),
        "current_role": first_value(candidate.get("current_role"), candidate.get("headline"), parsed.get("current_role"), parsed.get("headline")),
        "experience_years": first_value(candidate.get("experience_years"), candidate.get("total_experience_years"), parsed.get("experience_years"), parsed.get("total_experience_years")),
        "skills": first_value(candidate.get("skills"), parsed.get("skills")), "work_experience": first_value(candidate.get("work_experience"), parsed.get("work_experience")),
        "preferred_roles": preferences.get("preferred_roles") or raw.get("preferred_roles"), "preferred_locations": preferences.get("preferred_locations") or raw.get("location_preferences"),
        "remote_preference": preferences.get("remote_preference") or raw.get("work_type_preference"), "preferred_industries": preferences.get("preferred_industries") or raw.get("preferred_industries") or raw.get("target_industries"),
        "employment_types": preferences.get("employment_types") or raw.get("employment_types"), "willing_to_relocate": preferences.get("willing_to_relocate") if preferences.get("willing_to_relocate") is not None else raw.get("willing_to_relocate"),
        "open_to_opportunities": preferences.get("open_to_opportunities") if preferences.get("open_to_opportunities") is not None else raw.get("open_to_opportunities"), "notice_period": preferences.get("notice_period") or raw.get("notice_period") or raw.get("availability"),
        "expected_salary": preferences.get("expected_salary") or raw.get("salary_expectation"), "education": first_value(candidate.get("education"), parsed.get("education")),
        "certifications": first_value(raw.get("certifications"), candidate.get("candidate_certificates"), candidate.get("certifications"), parsed.get("certifications")), "projects": first_value(raw.get("projects"), parsed.get("projects")),
    }
    questions = []
    for topic in dependencies.topic_priority:
        if topic == "current_company":
            continue
        item = ledger_by_topic.get(topic) or {}
        status = item.get("status")
        if status == "ANSWERED" or values.get(topic) not in (None, "", []) or topic in evidence:
            continue
        question = dependencies.topic_questions.get(topic)
        if question:
            questions.append({"topic_id": topic, "question": question, "status": status or "NOT_ASKED"})
    return questions

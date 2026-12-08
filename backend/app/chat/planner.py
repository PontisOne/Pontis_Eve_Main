"""Pure validation helpers for candidate-specific conversation exploration."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError


class ExplorationProposal(BaseModel):
    topic_id: str = Field(min_length=3, max_length=120)
    category: Literal[
        "career_transition", "achievement", "project_ownership", "leadership",
        "career_motivation", "professional_experience", "career_direction",
    ]
    reason: str = Field(min_length=3, max_length=500)
    evidence: str = Field(min_length=3, max_length=1000)
    question_intent: str = Field(min_length=3, max_length=500)
    priority: Literal["high", "medium", "low"]
    optional: bool = True
    related_question_id: str | None = Field(default=None, max_length=160)


_PROPOSAL_CATEGORIES = {
    "career_transition", "achievement", "project_ownership", "leadership",
    "career_motivation", "professional_experience", "career_direction",
}


def parse_exploration_proposals(raw_output: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_output, str) or not raw_output.strip():
        return []
    text = raw_output.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    try:
        payload = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if isinstance(payload, dict):
        payload = payload.get("exploration_proposals", [])
    return payload if isinstance(payload, list) else []


def _context_text(context: Any) -> str:
    values: list[str] = []
    for fact in getattr(context, "candidate_facts", []) or []:
        values.extend(
            str(value) for value in (
                getattr(fact, "value", ""), getattr(fact, "evidence", "")
            ) if value
        )
    for message in getattr(context, "recent_turns", []) or []:
        values.append(str(message.get("content") or ""))
    return " ".join(values).casefold()


def _is_direct_candidate_question(message: str) -> bool:
    normalized = " ".join((message or "").split()).casefold()
    return bool(
        normalized.endswith("?")
        or re.match(
            r"^(what|why|how|can|could|do|does|are|is|where|when|which|who)\b",
            normalized,
        )
        or re.search(
            r"\b(?:what|which)\s+(?:information|info|details?|fields?)\b",
            normalized,
        )
        or re.search(
            r"\b(?:i\s+)?(?:guess|think)\s+(?:i\s+)?(?:have\s+)?"
            r"(?:covered|filled|completed)\s+(?:all|everything|the\s+details?)\b",
            normalized,
        )
        or re.search(
            r"\b(?:what|which)\b[^.?!]{0,80}\b(?:missing|need)\b|"
            r"\b(?:missing|need)\b[^.?!]{0,80}\b(?:profile|details?|information|fields?)\b",
            normalized,
        )
    )


def _is_disengaged(message: str) -> bool:
    normalized = " ".join((message or "").split()).casefold().strip(" .!\t\n")
    if normalized in {"ok", "okay", "thanks", "thank you", "got it", "fine", "sure", "yes", "no"}:
        return True
    return bool(re.search(
        r"\b(?:i\s+)?(?:don'?t|do not|wouldn'?t|will not)\s+(?:want|wish)\s+to\s+"
        r"(?:discuss|share|talk about)|\bprefer not to\b",
        normalized,
    ))


def validate_exploration_proposals(
    raw_proposals: list[dict[str, Any]],
    context: Any,
    *,
    latest_message: str,
) -> tuple[list[ExplorationProposal], list[dict[str, str]]]:
    """Keep only evidence-backed, relevant and not-yet-explored proposals."""
    valid: list[ExplorationProposal] = []
    dropped: list[dict[str, str]] = []
    known_topics = {
        str(topic).casefold()
        for topic in (getattr(context, "answered_questions", []) or [])
    }
    known_topics.update(
        str(item.get("topic_id") or item.get("field") or "").casefold()
        for item in (getattr(context, "pending_questions", []) or [])
        if isinstance(item, dict)
    )
    known_topics.update(
        str(item.get("topic_id") or item.get("field") or "").casefold()
        for item in (getattr(context, "skipped_questions", []) or [])
        if isinstance(item, dict)
    )
    known_topics.update(
        str(item.get("topic_id") or item.get("field") or "").casefold()
        for item in (getattr(context, "asked_questions", []) or [])
        if isinstance(item, dict)
    )
    source_text = _context_text(context)
    latest_is_query = _is_direct_candidate_question(latest_message)
    latest_is_disengaged = _is_disengaged(latest_message)
    recent_questions = [
        str(item.get("content") or "").casefold()
        for item in (getattr(context, "recent_turns", []) or [])
        if isinstance(item, dict)
        and item.get("role") == "assistant"
        and "?" in str(item.get("content") or "")
    ]
    seen: set[str] = set()
    for raw in raw_proposals:
        try:
            proposal = ExplorationProposal.model_validate(raw)
        except (ValidationError, TypeError, ValueError) as error:
            dropped.append({"reason": f"invalid proposal: {error}"})
            continue
        topic_key = proposal.topic_id.casefold()
        if topic_key in seen or topic_key in known_topics:
            dropped.append({"topic_id": proposal.topic_id, "reason": "already explored"})
            continue
        if proposal.category not in _PROPOSAL_CATEGORIES:
            dropped.append({"topic_id": proposal.topic_id, "reason": "unsupported category"})
            continue
        if proposal.evidence.casefold() not in source_text:
            dropped.append({"topic_id": proposal.topic_id, "reason": "evidence not present in context"})
            continue
        if latest_is_query:
            dropped.append({"topic_id": proposal.topic_id, "reason": "candidate query takes priority"})
            continue
        if latest_is_disengaged:
            dropped.append({"topic_id": proposal.topic_id, "reason": "candidate disengaged"})
            continue
        intent_words = {
            word for word in re.findall(r"[a-z0-9]+", proposal.question_intent.casefold())
            if len(word) > 3
        }
        if any(
            len(intent_words & {
                word for word in re.findall(r"[a-z0-9]+", question)
                if len(word) > 3
            }) >= 2
            for question in recent_questions
        ):
            dropped.append({"topic_id": proposal.topic_id, "reason": "recently asked"})
            continue
        seen.add(topic_key)
        valid.append(proposal)
    return valid, dropped


def validate_candidate_reply(reply: str, plan: Any, context: Any) -> str | None:
    """Return a deterministic rejection reason for unsafe or robotic replies."""
    if not isinstance(reply, str) or not reply.strip():
        return "empty reply"
    if reply.count("?") > 1:
        return "reply asked more than one question"
    lower = reply.casefold()
    if any(
        marker in lower
        for marker in ("conversation plan", "candidate_context", "mutationresult", "profile_updates")
    ):
        return "reply exposed internal planner terminology"
    should_ask = bool(getattr(plan, "should_ask", False))
    action = getattr(plan, "action", "")
    if should_ask and "?" not in reply:
        return "reply omitted the planned question"
    if (
        not should_ask
        and action not in {"answer_candidate_query", "acknowledge_and_continue"}
        and "?" in reply
    ):
        return "reply asked a question when the plan did not select one"

    known_fields = {
        "skills": ("skills", "technologies", "programming languages"),
        "preferred_roles": ("roles", "positions"),
        "preferred_locations": ("locations", "cities"),
        "employment_types": ("employment type", "full-time", "part-time"),
        "education": ("education", "degree"),
        "certifications": ("certification", "certificate"),
    }
    facts = " ".join(
        str(getattr(fact, "value", ""))
        for fact in getattr(context, "candidate_facts", []) or []
    ).casefold()
    for field, markers in known_fields.items():
        if any(re.search(rf"\b(?:what|which|tell me about)\b[^?]*\b{re.escape(marker)}\b", lower) for marker in markers) and facts:
            return f"reply re-asked known field {field}"
    return None

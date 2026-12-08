"""Derived candidate intelligence and search brief views."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class IntelligenceEvidence(BaseModel):
    value: Any
    category: str | None = None
    source: str
    evidence: str = ""
    verification_status: str = "unknown"
    confidence: float | None = None


class SearchBrief(BaseModel):
    target_job_titles: list[IntelligenceEvidence] = Field(default_factory=list)
    relevant_skills: list[IntelligenceEvidence] = Field(default_factory=list)
    experience_level: IntelligenceEvidence | None = None
    relevant_industries: list[IntelligenceEvidence] = Field(default_factory=list)
    preferred_locations: list[IntelligenceEvidence] = Field(default_factory=list)
    work_arrangement: list[IntelligenceEvidence] = Field(default_factory=list)
    compensation_expectations: list[IntelligenceEvidence] = Field(default_factory=list)
    domain_expertise: list[IntelligenceEvidence] = Field(default_factory=list)
    candidate_preferences: list[IntelligenceEvidence] = Field(default_factory=list)
    explicit_restrictions: list[IntelligenceEvidence] = Field(default_factory=list)


class CandidateIntelligenceProfile(BaseModel):
    professional_summary: dict[str, Any] = Field(default_factory=dict)
    career_history: list[IntelligenceEvidence] = Field(default_factory=list)
    skills_and_expertise: list[IntelligenceEvidence] = Field(default_factory=list)
    projects_and_ownership: list[IntelligenceEvidence] = Field(default_factory=list)
    achievements: list[IntelligenceEvidence] = Field(default_factory=list)
    career_motivation: list[IntelligenceEvidence] = Field(default_factory=list)
    job_preferences: list[IntelligenceEvidence] = Field(default_factory=list)
    outstanding_information: list[IntelligenceEvidence] = Field(default_factory=list)
    narrative_facts: list[IntelligenceEvidence] = Field(default_factory=list)
    conversation_memory: dict[str, Any] = Field(default_factory=dict)
    search_brief: SearchBrief = Field(default_factory=SearchBrief)


def _as_list(value: Any) -> list[Any]:
    if value in (None, "", []):
        return []
    return value if isinstance(value, list) else [value]


def _evidence(value: Any, source: str, evidence: str, status: str = "unknown", confidence: float | None = None, category: str | None = None) -> IntelligenceEvidence:
    return IntelligenceEvidence(
        value=value,
        category=category,
        source=source,
        evidence=evidence,
        verification_status=status,
        confidence=confidence,
    )


def _profile_evidence(value: Any, field: str) -> IntelligenceEvidence:
    return _evidence(value, "candidate_profile", f"candidate.{field}", "candidate_confirmed", 1.0)


def build_candidate_intelligence(
    profile: dict[str, Any],
    preferences: dict[str, Any] | None = None,
    ledger: list[dict[str, Any]] | None = None,
) -> CandidateIntelligenceProfile:
    """Build a derived, provenance-carrying view without writing authoritative data."""
    profile = profile or {}
    preferences = preferences or profile.get("_prefs_row") or {}
    raw = profile.get("raw_data") or {}
    if isinstance(raw, str):
        try:
            import json

            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = {}
    raw = raw if isinstance(raw, dict) else {}

    facts: list[IntelligenceEvidence] = []
    for item in raw.get("narrative_facts") or []:
        if not isinstance(item, dict) or item.get("verification_status") == "superseded":
            continue
        value = item.get("value")
        if value:
            facts.append(_evidence(
                value,
                item.get("source_channel") or "narrative_fact",
                item.get("evidence") or "",
                item.get("verification_status") or "candidate_stated",
                item.get("confidence"),
                item.get("category"),
            ))

    experience = [
        _profile_evidence(item, "work_experience")
        for item in _as_list(profile.get("experience") or profile.get("work_experience"))
        if item
    ]
    skills = [
        _profile_evidence(item, "skills")
        for item in _as_list(profile.get("keySkills") or profile.get("skills"))
        if item
    ]
    skills.extend(fact for fact in facts if fact.value and "skill" in fact.evidence.casefold())
    projects = [
        _profile_evidence(item, "projects")
        for item in _as_list(profile.get("projects") or raw.get("projects"))
        if item
    ]
    achievements = [fact for fact in facts if fact.category in {"achievement", "measurable_impact", "leadership"}]
    transitions = [fact for fact in facts if fact.category == "career_transition"]
    motivation = [
        fact for fact in facts
        if fact.category in {"career_motivation", "professional_interests", "career_aspirations"}
    ]
    preferences_view = []
    for field in (
        "preferred_roles", "preferred_locations", "preferred_industries",
        "employment_types", "remote_preference", "willing_to_relocate",
        "expected_salary", "notice_period",
    ):
        value = preferences.get(field)
        if value not in (None, "", []):
            preferences_view.append(_profile_evidence(value, f"candidate_preferences.{field}"))

    missing = []
    for item in ledger or profile.get("missing_questions") or []:
        if isinstance(item, dict) and item.get("question"):
            missing.append(_evidence(
                item["question"],
                "candidate_intake_ledger",
                item.get("topic_id", ""),
                str(item.get("status") or "unresolved").casefold(),
            ))

    summary = {
        "professional_background": profile.get("bio") or profile.get("summary") or None,
        "experience_years": profile.get("experience_years"),
        "main_expertise": [item.value for item in skills[:20]],
        "current_direction": [item.value for item in preferences_view if "preferred_roles" in item.evidence],
    }
    brief = SearchBrief(
        target_job_titles=[item for item in preferences_view if "preferred_roles" in item.evidence],
        relevant_skills=skills[:30],
        experience_level=_profile_evidence(profile.get("experience_years"), "experience_years")
        if profile.get("experience_years") not in (None, "") else None,
        relevant_industries=[item for item in preferences_view if "preferred_industries" in item.evidence],
        preferred_locations=[item for item in preferences_view if "preferred_locations" in item.evidence],
        work_arrangement=[item for item in preferences_view if "remote_preference" in item.evidence],
        compensation_expectations=[item for item in preferences_view if "expected_salary" in item.evidence],
        domain_expertise=transitions + motivation,
        candidate_preferences=preferences_view,
        explicit_restrictions=[item for item in preferences_view if any(
            token in item.evidence for token in ("willing_to_relocate", "preferred_locations", "remote_preference")
        )],
    )
    return CandidateIntelligenceProfile(
        professional_summary=summary,
        career_history=experience + transitions,
        skills_and_expertise=skills,
        projects_and_ownership=projects + [fact for fact in facts if fact.category in {"project_ownership", "project_contribution"}],
        achievements=achievements,
        career_motivation=motivation,
        job_preferences=preferences_view,
        outstanding_information=missing,
        narrative_facts=facts[-30:],
        conversation_memory=raw.get("conversation_memory") if isinstance(raw.get("conversation_memory"), dict) else {},
        search_brief=brief,
    )


def build_unified_candidate_memory(
    profile: dict[str, Any] | None,
    preferences: dict[str, Any] | None = None,
    recent_messages: list[dict[str, Any]] | None = None,
    *,
    max_recent_messages: int = 6,
) -> dict[str, Any]:
    """Build the shared durable-memory projection used by chat and voice.

    Profile fields, active narrative facts, conversation memory, and derived
    intelligence are durable candidate state. Recent messages are deliberately
    bounded and remain temporary context rather than becoming memory.
    """
    profile = profile or {}
    raw = profile.get("raw_data") or {}
    if isinstance(raw, str):
        try:
            import json

            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = {}
    raw = raw if isinstance(raw, dict) else {}
    active_facts = [
        item for item in (raw.get("narrative_facts") or [])
        if isinstance(item, dict) and item.get("verification_status") != "superseded"
    ]
    bounded_recent = [
        message for message in (recent_messages or [])[-max_recent_messages:]
        if isinstance(message, dict) and message.get("role") in {"user", "assistant"}
    ]
    return {
        "candidate_id": str(profile.get("candidate_id") or profile.get("id") or "") or None,
        "narrative_facts": active_facts[-30:],
        "conversation_memory": (
            raw.get("conversation_memory")
            if isinstance(raw.get("conversation_memory"), dict)
            else {}
        ),
        "candidate_intelligence": build_candidate_intelligence(
            profile, preferences
        ).model_dump(mode="json"),
        "recent_turns": bounded_recent,
    }

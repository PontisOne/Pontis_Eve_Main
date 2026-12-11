"""Validated, cached role-evaluation contract used by the profile meter."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class RoleCompetency(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    importance: str = Field(pattern="^(required|preferred)$")
    evidence_expected: str = Field(default="", max_length=500)


class RoleEvaluation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str = Field(min_length=1, max_length=160)
    competencies: list[RoleCompetency] = Field(default_factory=list, max_length=30)
    demonstrated: list[str] = Field(default_factory=list, max_length=50)
    missing: list[str] = Field(default_factory=list, max_length=50)
    partially_demonstrated: list[str] = Field(default_factory=list, max_length=50)
    underrepresented: list[str] = Field(default_factory=list, max_length=50)
    questions: list[str] = Field(default_factory=list, max_length=10)
    confidence: float = Field(ge=0, le=1)
    evidence_fingerprint: str = Field(min_length=8, max_length=64)


def resolve_primary_role(
    raw: dict[str, Any] | None,
    preferences: dict[str, Any] | None = None,
) -> str:
    """Resolve one role while preserving legacy multi-role candidates."""
    raw = raw if isinstance(raw, dict) else {}
    preferences = preferences if isinstance(preferences, dict) else {}
    explicit = raw.get("primary_target_role") or preferences.get("primary_target_role")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    writer = raw.get("profile_writer") if isinstance(raw.get("profile_writer"), dict) else {}
    filters = writer.get("filters") if isinstance(writer.get("filters"), dict) else {}
    writer_roles = filters.get("target_titles") or []
    if isinstance(writer_roles, list) and writer_roles and str(writer_roles[0]).strip():
        return str(writer_roles[0]).strip()
    for values in (preferences.get("preferred_roles"), raw.get("preferred_roles")):
        if isinstance(values, list) and values and str(values[0]).strip():
            return str(values[0]).strip()
    return ""


def evidence_fingerprint(candidate: dict[str, Any], role: str) -> str:
    payload = {
        "role": role.strip().casefold(),
        "skills": candidate.get("skills") or [],
        "work_experience": candidate.get("work_experience") or [],
        "projects": candidate.get("projects") or [],
        "education": candidate.get("education") or [],
        "certifications": candidate.get("certifications") or [],
        "summary": candidate.get("summary") or candidate.get("bio") or "",
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def validate_snapshot(
    value: Any, *, role: str, fingerprint: str
) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    try:
        result = RoleEvaluation.model_validate(value)
    except Exception:
        return None
    if (
        result.role.strip().casefold() != role.strip().casefold()
        or result.evidence_fingerprint != fingerprint
    ):
        return None
    return result.model_dump(mode="json")

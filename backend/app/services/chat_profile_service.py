"""Explicit Chat-to-profile contract.

Chat owns conversational intent and clarification. Candidate Profile owns
canonical normalization and persistence. This module is the narrow adapter
between those boundaries; it deliberately does not import ``server`` or
duplicate Candidate Profile merge rules.
"""

from dataclasses import dataclass
from typing import Any, Callable, Protocol


class ProfileUpdatePort(Protocol):
    """Operations supplied by the owning profile implementation."""

    def infer_updates(self, message: str) -> dict[str, Any]: ...

    def extract_updates(self, reply: str, candidate_message: str = "") -> tuple[str, dict | None]: ...

    def preflight(self, message: str, candidate: dict, history: list[dict]) -> dict | None: ...

    def cache_decision(self, preflight: dict | None, candidate: dict | None, topic: str | None) -> dict: ...

    def incomplete_experience(self, updates: dict | None, candidate: dict | None) -> list[str]: ...

    def duplicate_update(self, candidate: dict, updates: dict | None) -> tuple[str, str] | None: ...


@dataclass(frozen=True)
class ChatProfileService:
    """Injectable adapter used by Chat orchestration and route compatibility."""

    port: ProfileUpdatePort

    def infer_updates(self, message: str) -> dict[str, Any]:
        return self.port.infer_updates(message)

    def extract_updates(self, reply: str, candidate_message: str = "") -> tuple[str, dict | None]:
        return self.port.extract_updates(reply, candidate_message)

    def preflight(self, message: str, candidate: dict, history: list[dict]) -> dict | None:
        return self.port.preflight(message, candidate, history)

    def cache_decision(self, preflight: dict | None, candidate: dict | None, topic: str | None) -> dict:
        return self.port.cache_decision(preflight, candidate, topic)

    def incomplete_experience(self, updates: dict | None, candidate: dict | None) -> list[str]:
        return self.port.incomplete_experience(updates, candidate)

    def duplicate_update(self, candidate: dict, updates: dict | None) -> tuple[str, str] | None:
        return self.port.duplicate_update(candidate, updates)


def certification_extraction_updates(result: Any) -> dict | None:
    """Map the shared extractor's certification result to Chat's contract."""
    if getattr(result, "status", None) != "ok" or getattr(result, "target_field", None) != "certifications":
        return None
    value = result.value if isinstance(result.value, dict) else {}
    name = value.get("name")
    return {"certifications": [name.strip()]} if isinstance(name, str) and name.strip() else None


def skills_extraction_updates(result: Any, merge_skills: Callable[[list, list], list]) -> dict | None:
    """Map shared skill extraction without taking ownership of normalization."""
    if getattr(result, "status", None) != "ok" or getattr(result, "target_field", None) != "skills":
        return None
    values = result.value if isinstance(result.value, list) else []
    skills = [item.strip() for item in values if isinstance(item, str) and item.strip()]
    return {"skills": merge_skills([], skills)} if skills else None


def education_extraction_updates(result: Any, normalize_text: Callable[[Any], str]) -> dict | None:
    """Map education extraction to the established persistence shape."""
    if getattr(result, "status", None) != "ok" or getattr(result, "target_field", None) != "education":
        return None
    values = result.value if isinstance(result.value, list) else []
    records: list[dict[str, str]] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        degree = normalize_text(value.get("degree"))
        institution = normalize_text(value.get("institution"))
        if not degree or not institution:
            continue
        record = {"degree": degree, "institution": institution}
        specialization = normalize_text(value.get("specialization"))
        if specialization:
            record["field_of_study"] = specialization
        end_date = normalize_text(value.get("end_date"))
        if not end_date and value.get("graduation_year") is not None:
            end_date = str(value["graduation_year"])
        if end_date:
            record["end_date"] = end_date
        start_date = normalize_text(value.get("start_date"))
        if start_date:
            record["start_date"] = start_date
        records.append(record)
    return {"education": records} if records else None

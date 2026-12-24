"""Prompt-first Eve analyst, meter, and profile-writer contracts.

This module keeps the model-owned interpretation separate from persistence.
The analyst and writer may fail independently; callers retain the last valid
result instead of replacing a candidate profile with a partial response.
"""

from __future__ import annotations

import hashlib
import json
import re
import logging
from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.profile import eve_prompts as _prompts

logger = logging.getLogger(__name__)


def extract_json(value: str | None) -> dict[str, Any] | None:
    """Extract the first JSON object from a provider response.

    Sarvam may include reasoning tags or a small amount of surrounding text
    even when JSON mode is requested.  Callers still validate the returned
    object against their own contract; this helper only removes transport
    noise and never invents fields.
    """
    if not isinstance(value, str):
        return None
    cleaned = re.sub(
        r"<think\b[^>]*>.*?</think>", "", value, flags=re.IGNORECASE | re.DOTALL
    )
    cleaned = re.sub(r"<think\b[^>]*>.*$", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(cleaned[start : end + 1])
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


DIMENSIONS = (
    "story_motivation",
    "recent_impact",
    "skills_depth",
    "domain_scope",
    "target_direction",
    "preferences",
    "location_auth",
    "comp_logistics",
)
WEIGHTS = {
    "story_motivation": 15,
    "recent_impact": 15,
    "skills_depth": 15,
    "domain_scope": 10,
    "target_direction": 15,
    "preferences": 10,
    "location_auth": 10,
    "comp_logistics": 10,
}
FRACTION = {0: 0.0, 1: 0.3, 2: 0.6, 3: 0.9, 4: 1.0}


class AnalystDimension(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    evidence: str = Field(default="", max_length=500)
    resume_level: int = Field(ge=0, le=4)
    conversation_level: int = Field(ge=0, le=4)
    gap: str = Field(default="", max_length=1000)

    @field_validator("evidence", mode="before")
    @classmethod
    def truncate_evidence(cls, value: Any) -> str:
        return str(value or "")[:500]


class AnalystResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimensions: list[AnalystDimension]


class ProfileWriterResult(BaseModel):
    """Validated envelope; nested writer values remain JSON-compatible."""

    model_config = ConfigDict(extra="forbid")

    display: dict[str, Any]
    filters: dict[str, Any]
    semantic_documents: list[dict[str, Any]]
    to_confirm: list[dict[str, Any]]
    change_summary: list[str]

    @field_validator("to_confirm")
    @classmethod
    def limit_confirmations(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(value) > 3:
            raise ValueError("profile writer may return at most three confirmations")
        return value


def _strict_object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_WRITER_BULLET = _strict_object(
    {
        "text": {"type": "string"},
        "number_status": {"type": "string", "enum": ["stated", "approximate", "none"]},
    }
)
_WRITER_EXPERIENCE = _strict_object(
    {
        "kind": {
            "type": "string",
            "enum": [
                "job",
                "internship",
                "contract_or_freelance",
                "volunteer_or_community",
            ],
        },
        "title": {"type": "string"},
        "equivalent_titles": {"type": "array", "items": {"type": "string"}},
        "company": {"type": "string"},
        "start": {"type": ["string", "null"]},
        "end": {"type": ["string", "null"]},
        "location": {"type": ["string", "null"]},
        "industry": {"type": ["string", "null"]},
        "scope": {"type": ["string", "null"]},
        "bullets": {"type": "array", "items": _WRITER_BULLET},
        "skills_used": {"type": "array", "items": {"type": "string"}},
        "counts_toward_experience": {
            "type": "string",
            "enum": ["yes", "no", "unconfirmed"],
        },
    }
)
_WRITER_SKILL = _strict_object(
    {
        "evidence": {"type": "string"},
        "name": {"type": "string"},
        "also_known_as": {"type": "array", "items": {"type": "string"}},
        "source": {"type": "string", "enum": ["resume", "candidate", "both"]},
    }
)
_WRITER_EDUCATION = _strict_object(
    {
        "credential": {"type": "string"},
        "institution": {"type": ["string", "null"]},
        "year": {"type": ["string", "null"]},
    }
)
_WRITER_CERTIFICATION = _strict_object(
    {
        "name": {"type": "string"},
        "issuer": {"type": ["string", "null"]},
        "year": {"type": ["string", "null"]},
        "source": {"type": "string", "enum": ["resume", "candidate", "both"]},
    }
)
_WRITER_DISPLAY = _strict_object(
    {
        "headline": {"type": ["string", "null"]},
        "summary": {"type": "string"},
        "highlights": {"type": "array", "items": {"type": "string"}},
        "experience": {"type": "array", "items": _WRITER_EXPERIENCE},
        "skills": {"type": "array", "items": _WRITER_SKILL},
        "education": {"type": "array", "items": _WRITER_EDUCATION},
        "certifications": {"type": "array", "items": _WRITER_CERTIFICATION},
    }
)
_WRITER_FILTERS = _strict_object(
    {
        "base_location": _strict_object(
            {
                "city": {"type": ["string", "null"]},
                "region": {"type": ["string", "null"]},
                "country": {"type": ["string", "null"]},
            }
        ),
        "work_modes": {
            "type": "array",
            "items": {"type": "string", "enum": ["remote", "hybrid", "on_site"]},
        },
        "target_countries": {"type": "array", "items": {"type": "string"}},
        "work_authorization": {
            "type": "array",
            "items": _strict_object(
                {
                    "country": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["authorized", "needs_sponsorship", "unknown"],
                    },
                    "detail": {"type": ["string", "null"]},
                }
            ),
        },
        "licences": {
            "type": "array",
            "items": _strict_object(
                {
                    "name": {"type": "string"},
                    "region": {"type": ["string", "null"]},
                    "status": {
                        "type": "string",
                        "enum": ["held", "in_progress", "not_held", "unknown"],
                    },
                }
            ),
        },
        "salary": _strict_object(
            {
                "min": {"type": ["number", "null"]},
                "max": {"type": ["number", "null"]},
                "currency": {"type": ["string", "null"]},
                "period": {
                    "type": ["string", "null"],
                    "enum": ["year", "month", "hour", None],
                },
                "flexible": {"type": ["boolean", "null"]},
                "stated_as": {"type": ["string", "null"]},
            }
        ),
        "availability_text": {"type": ["string", "null"]},
        "willing_to_relocate": {"type": ["boolean", "null"]},
        "available_in_weeks": {"type": ["integer", "null"]},
        "employment_types": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": [
                    "full_time",
                    "part_time",
                    "contract",
                    "freelance",
                    "internship",
                ],
            },
        },
        "current_level": {
            "type": ["string", "null"],
            "enum": [
                "entry",
                "mid",
                "senior",
                "lead",
                "manager",
                "director",
                "executive",
                None,
            ],
        },
        "target_levels": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": [
                    "entry",
                    "mid",
                    "senior",
                    "lead",
                    "manager",
                    "director",
                    "executive",
                ],
            },
        },
        "target_titles": {"type": "array", "items": {"type": "string"}},
        "industries": {"type": "array", "items": {"type": "string"}},
        "search_context": {"type": ["string", "null"]},
    }
)
WRITER_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "pontis_profile_writer",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "display": _WRITER_DISPLAY,
                "filters": _WRITER_FILTERS,
                "semantic_documents": {
                    "type": "array",
                    "items": _strict_object(
                        {
                            "type": {
                                "type": "string",
                                "enum": [
                                    "overview",
                                    "role",
                                    "skills",
                                    "credentials",
                                    "target",
                                ],
                            },
                            "ref": {"type": ["string", "null"]},
                            "text": {"type": "string"},
                        }
                    ),
                },
                "to_confirm": {
                    "type": "array",
                    "maxItems": 3,
                    "items": _strict_object(
                        {
                            "kind": {
                                "type": "string",
                                "enum": [
                                    "overlap",
                                    "internship",
                                    "quantify_impact",
                                    "skill_mapping",
                                    "title_mapping",
                                    "date_unclear",
                                    "implausible_value",
                                    "other",
                                ],
                            },
                            "ask": {"type": "string"},
                            "why": {"type": "string"},
                        }
                    ),
                },
                "change_summary": {"type": "array", "items": {"type": "string"}},
            },
            "required": [
                "display",
                "filters",
                "semantic_documents",
                "to_confirm",
                "change_summary",
            ],
            "additionalProperties": False,
        },
    },
}


ANALYST_PROMPT = _prompts.ANALYST_PROMPT
WRITER_PROMPT = _prompts.WRITER_PROMPT


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return json.dumps(value, ensure_ascii=False, default=str)


def _resume_text(resume: Any) -> str:
    """Return the resume as text, preferring the extracted plain text."""
    if isinstance(resume, dict):
        text = _text(resume.get("resume_text"))
        if text:
            return text
        parsed = resume.get("parsed_resume")
        return _text(parsed) if parsed else ""
    return _text(resume)


def _new_messages_text(messages: Any) -> str:
    if not messages:
        return ""
    if isinstance(messages, str):
        return messages.strip()
    lines = []
    for item in messages:
        if isinstance(item, dict):
            content = _text(item.get("content"))
        else:
            content = _text(item)
        if content:
            lines.append(content)
    return "\n".join(lines)


def format_analyst_message(inputs: dict[str, Any]) -> str:
    """Build the analyst user message from the documented template."""
    return (
        f"RESUME:\n{_resume_text(inputs.get('RESUME'))}\n\n"
        f"VOICE_TRANSCRIPT:\n{_text(inputs.get('VOICE_TRANSCRIPT'))}\n\n"
        f"CHAT_TRANSCRIPT:\n{_text(inputs.get('CHAT_TRANSCRIPT'))}"
    )


def _in_schema_order(value: Any, schema: dict[str, Any]) -> Any:
    """The saved profile with its keys in the order the writer returns them.

    Postgres reorders the keys of stored JSON. The writer copies the profile
    it is shown, and with "type" last it left that key out of its documents,
    which cost the whole run.
    """
    if isinstance(value, dict):
        properties = schema.get("properties") or {}
        known = [key for key in properties if key in value]
        other = [key for key in value if key not in properties]
        return {
            key: _in_schema_order(value[key], properties.get(key) or {})
            for key in [*known, *other]
        }
    if isinstance(value, list):
        return [_in_schema_order(item, schema.get("items") or {}) for item in value]
    return value


def format_writer_message(inputs: dict[str, Any]) -> str:
    """Build the profile-writer user message from the documented template."""
    previous = inputs.get("PREVIOUS_PROFILE")
    previous = _in_schema_order(previous, WRITER_SCHEMA["json_schema"]["schema"])
    previous_text = (
        json.dumps(previous, ensure_ascii=False, default=str) if previous else ""
    )
    # Optional sections sit before NEW_MESSAGES so the documented order of the
    # base template is unchanged. Each is sent only when it carries something.
    optional = ""
    if inputs.get("NEW_VOICE_CALL"):
        optional += (
            "NEW_VOICE_CALL:\nyes - the voice transcript has new content since "
            "PREVIOUS_PROFILE was written. Rebuild experience per rule 3a.\n\n"
        )
    if _text(inputs.get("ROLE_EVIDENCE")):
        optional += f"ROLE_EVIDENCE:\n{_text(inputs.get('ROLE_EVIDENCE'))}\n\n"
    if _text(inputs.get("WRITER_FEEDBACK")):
        optional += f"WRITER_FEEDBACK:\n{_text(inputs.get('WRITER_FEEDBACK'))}\n\n"
    return (
        f"RESUME:\n{_resume_text(inputs.get('RESUME'))}\n\n"
        f"PREVIOUS_PROFILE:\n{previous_text}\n\n"
        f"VOICE_TRANSCRIPT:\n{_text(inputs.get('VOICE_TRANSCRIPT'))}\n\n"
        f"CHAT_TRANSCRIPT:\n{_text(inputs.get('CHAT_TRANSCRIPT'))}\n\n"
        f"{optional}"
        f"NEW_MESSAGES:\n{_new_messages_text(inputs.get('NEW_MESSAGES'))}"
    )


_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def _month_index(value: Any, is_end: bool, today: date) -> int | None:
    """'YYYY-MM', 'YYYY' or 'present' to a month index; None when unknown."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip().lower()
    if value == "present":
        return today.year * 12 + today.month
    match = re.fullmatch(r"(\d{4})(?:-(\d{1,2}))?", value)
    if not match:
        return None
    year = int(match.group(1))
    month = int(match.group(2)) if match.group(2) else (12 if is_end else 1)
    if not 1 <= month <= 12:
        return None
    return year * 12 + month


def _format_month(index: int) -> str:
    year, month0 = divmod(index - 1, 12)
    return f"{_MONTHS[month0]} {year}"


def analyse_experience_dates(
    experience: list[dict[str, Any]] | None,
    *,
    today: date | None = None,
    gap_threshold: int = 6,
    overlap_threshold: int = 2,
) -> dict[str, Any]:
    """Compute total experience, gaps and overlaps from writer experience dates.

    Implements section 6 of the profile-writer document: the model only
    returns dates and code does the arithmetic.
    """
    today = today or date.today()
    spans: list[tuple[int, int, dict[str, Any]]] = []
    for entry in experience or []:
        if not isinstance(entry, dict) or entry.get("kind") == "volunteer_or_community":
            continue
        start = _month_index(entry.get("start"), False, today)
        end = _month_index(entry.get("end"), True, today)
        if start is None or end is None or end < start:
            continue
        spans.append((start, end, entry))
    spans.sort(key=lambda span: span[0])

    merged: list[list[int]] = []
    for start, end, entry in spans:
        if entry.get("counts_toward_experience") != "yes":
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    total = sum(end - start + 1 for start, end in merged)

    gaps: list[tuple[int, int, int]] = []
    furthest: int | None = None
    for start, end, _entry in spans:
        if furthest is not None and start - furthest - 1 >= gap_threshold:
            gaps.append((furthest + 1, start - 1, start - furthest - 1))
        furthest = end if furthest is None else max(furthest, end)

    overlaps: list[tuple[str, str, int]] = []
    for i in range(len(spans)):
        for j in range(i + 1, len(spans)):
            (s1, e1, a), (s2, e2, b) = spans[i], spans[j]
            months = min(e1, e2) - max(s1, s2) + 1
            if months >= overlap_threshold:
                overlaps.append(
                    (str(a.get("title") or ""), str(b.get("title") or ""), months)
                )

    return {
        "years": total // 12,
        "months": total % 12,
        "gaps": gaps,
        "overlaps": overlaps,
    }


def resume_notes(result: dict[str, Any]) -> str:
    """Render date findings as the voice prompt's resumeNotes text."""
    lines = []
    for start, end, months in result.get("gaps") or []:
        lines.append(
            f"Possible gap: {_format_month(start)} to {_format_month(end)}, "
            f"about {months} months."
        )
    for first, second, months in result.get("overlaps") or []:
        lines.append(f"Overlapping dates: {first} and {second}, about {months} months.")
    return "\n".join(lines)


ANALYST_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "eve_profile_levels",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "dimensions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "enum": list(DIMENSIONS)},
                            "evidence": {"type": "string"},
                            "resume_level": {
                                "type": "integer",
                                "enum": [0, 1, 2, 3, 4],
                            },
                            "conversation_level": {
                                "type": "integer",
                                "enum": [0, 1, 2, 3, 4],
                            },
                            "gap": {"type": "string"},
                        },
                        "required": [
                            "id",
                            "evidence",
                            "resume_level",
                            "conversation_level",
                            "gap",
                        ],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["dimensions"],
            "additionalProperties": False,
        },
    },
}


def meter_from_analyst(result: AnalystResult) -> dict[str, Any]:
    by_id = {item.id: item for item in result.dimensions}
    if set(by_id) != set(DIMENSIONS) or len(result.dimensions) != len(DIMENSIONS):
        raise ValueError("analyst must return exactly one result for each dimension")
    score = round(
        sum(
            WEIGHTS[dimension]
            * (
                0.7 * FRACTION[by_id[dimension].conversation_level]
                + 0.3
                * max(
                    FRACTION[by_id[dimension].resume_level],
                    FRACTION[by_id[dimension].conversation_level],
                )
            )
            for dimension in DIMENSIONS
        )
    )
    label = "Weak" if score < 70 else "Developing" if score < 90 else "Strong"
    return {
        "percent": score,
        "label": label,
        "roles_open": (
            by_id["target_direction"].conversation_level >= 2
            and by_id["location_auth"].conversation_level >= 2
        ),
        "visible_to_adam": score >= 80,
        "dimensions": [item.model_dump(mode="json") for item in result.dimensions],
    }


def _json_content(response: Any) -> dict[str, Any]:
    content = response.choices[0].message.content or ""
    payload = extract_json(content)
    if payload is None:
        raise ValueError("model output was not a JSON object")
    return payload


def _writer_schema_diagnostics(payload: dict[str, Any]) -> dict[str, Any]:
    required_display_fields = (
        "headline",
        "summary",
        "highlights",
        "experience",
        "skills",
        "education",
        "certifications",
    )
    display = payload.get("display")
    display_keys = list(display) if isinstance(display, dict) else []
    return {
        "top_level_keys": list(payload),
        "display_exists": "display" in payload,
        "display_type": type(display).__name__,
        "display_keys": display_keys,
        "display_missing_fields": [
            key
            for key in required_display_fields
            if not isinstance(display, dict) or key not in display
        ],
        "display_unexpected_fields": (
            [key for key in display if key not in required_display_fields]
            if isinstance(display, dict)
            else []
        ),
        "field_types": {
            key: type(payload.get(key)).__name__
            for key in (
                "filters",
                "semantic_documents",
                "to_confirm",
                "change_summary",
            )
        },
    }


_EXPERIENCE_KINDS = {
    "job",
    "internship",
    "contract_or_freelance",
    "volunteer_or_community",
}
_NUMBER_STATUS = {"stated", "approximate", "none"}
_SKILL_SOURCES = {"resume", "candidate", "both"}
_DOCUMENT_TYPES = {"overview", "role", "skills", "credentials", "target"}
_CONFIRM_KINDS = {
    "overlap",
    "internship",
    "quantify_impact",
    "skill_mapping",
    "title_mapping",
    "date_unclear",
    "implausible_value",
    "other",
}
_WORK_MODES = {"remote", "hybrid", "on_site"}
_EMPLOYMENT_TYPES = {"full_time", "part_time", "contract", "freelance", "internship"}
_LEVELS = {"entry", "mid", "senior", "lead", "manager", "director", "executive"}
_SALARY_PERIODS = {"year", "month", "hour"}
_AUTH_STATUS = {"authorized", "needs_sponsorship", "unknown"}
_LICENCE_STATUS = {"held", "in_progress", "not_held", "unknown"}


def _enum_token(value: Any) -> str:
    return re.sub(r"[\s\-]+", "_", str(value or "").strip().lower())


def _enum_list(values: Any, allowed: set[str], label: str) -> list[str]:
    """Keep only valid enum values; variants like 'on-site' map to 'on_site'."""
    if not isinstance(values, list):
        raise ValueError(f"profile writer {label} must be a list")
    output: list[str] = []
    for value in values:
        token = _enum_token(value)
        if token == "onsite":
            token = "on_site"
        if token in allowed and token not in output:
            output.append(token)
    return output


def _optional_text(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _repair_certifications(value: Any) -> list[dict[str, Any]]:
    """Coerce the writer's certifications into the schema shape.

    Accepts a list (or a single item) of names or objects. Entries without a
    name are dropped, missing issuer/year become null and an unknown source
    becomes "candidate". Nothing is invented.
    """
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    repaired: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            name = _optional_text(
                item.get("name") or item.get("title") or item.get("certification")
            )
            issuer = _optional_text(item.get("issuer") or item.get("organization"))
            year = _optional_text(item.get("year") or item.get("date"))
            source = _enum_token(item.get("source"))
        else:
            name, issuer, year, source = _optional_text(item), None, None, ""
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        repaired.append(
            {
                "name": name,
                "issuer": issuer,
                "year": year,
                "source": source if source in _SKILL_SOURCES else "candidate",
            }
        )
    return repaired


def _validate_writer_shape(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate a writer payload against the documented schema.

    Validation happens before anything else touches the payload. A missing
    section, a missing required key or a wrongly typed value rejects the run,
    so the caller keeps the previous profile. Only enum spellings are
    normalised (an unknown enum value inside a list is dropped and an unknown
    nullable enum becomes null); no content is ever invented.
    """

    def required(mapping: Any, keys: tuple[str, ...], label: str) -> dict[str, Any]:
        missing = [
            key for key in keys if not isinstance(mapping, dict) or key not in mapping
        ]
        if missing:
            raise ValueError(
                f"profile writer missing {label} fields: {', '.join(missing)}"
            )
        return mapping

    def string(value: Any, label: str) -> str:
        if not isinstance(value, str):
            raise ValueError(f"profile writer {label} must be text")
        return value

    def optional_string(value: Any, label: str) -> str | None:
        if value is not None and not isinstance(value, str):
            raise ValueError(f"profile writer {label} must be text or null")
        return value

    def string_list(value: Any, label: str) -> list[str]:
        if not isinstance(value, list) or not all(
            isinstance(item, str) for item in value
        ):
            raise ValueError(f"profile writer {label} must be a list of text")
        return value

    sections = {
        "display",
        "filters",
        "semantic_documents",
        "to_confirm",
        "change_summary",
    }
    if not sections <= set(payload):
        raise ValueError("profile writer top-level sections are invalid")
    # In json_object mode the model sometimes adds stray top-level keys (for
    # example "counts_toward_experience"). They are not part of the profile;
    # drop them instead of discarding the whole run.
    for key in set(payload) - sections:
        payload.pop(key)

    display = required(
        payload["display"],
        ("headline", "summary", "highlights", "experience", "skills", "education"),
        "display",
    )
    optional_string(display["headline"], "headline")
    string(display["summary"], "summary")
    string_list(display["highlights"], "highlights")
    if not isinstance(display["experience"], list):
        raise ValueError("profile writer experience must be a list")
    _sanitize_experience_writing(display["experience"])
    for role in display["experience"]:
        role = required(
            role,
            (
                "kind",
                "title",
                "equivalent_titles",
                "company",
                "start",
                "end",
                "location",
                "industry",
                "scope",
                "bullets",
                "skills_used",
                "counts_toward_experience",
            ),
            "experience",
        )
        if role["kind"] not in _EXPERIENCE_KINDS:
            raise ValueError("profile writer experience kind is invalid")
        string(role["title"], "experience title")
        string(role["company"], "experience company")
        string_list(role["equivalent_titles"], "equivalent titles")
        string_list(role["skills_used"], "skills used")
        for key in ("start", "end", "location", "industry", "scope"):
            optional_string(role[key], f"experience {key}")
        if role["counts_toward_experience"] not in {"yes", "no", "unconfirmed"}:
            raise ValueError("profile writer counts_toward_experience is invalid")
        if not isinstance(role["bullets"], list):
            raise ValueError("profile writer bullets are invalid")
        for bullet in role["bullets"]:
            bullet = required(bullet, ("text", "number_status"), "bullet")
            string(bullet["text"], "bullet text")
            if bullet["number_status"] not in _NUMBER_STATUS:
                raise ValueError("profile writer number status is invalid")
    if not isinstance(display["skills"], list) or not isinstance(
        display["education"], list
    ):
        raise ValueError("profile writer skills and education must be lists")
    for skill in display["skills"]:
        skill = required(
            skill, ("evidence", "name", "also_known_as", "source"), "skill"
        )
        string(skill["name"], "skill name")
        string(skill["evidence"], "skill evidence")
        string_list(skill["also_known_as"], "skill synonyms")
        if skill["source"] not in _SKILL_SOURCES:
            skill["source"] = "candidate"
    for education in display["education"]:
        education = required(
            education, ("credential", "institution", "year"), "education"
        )
        string(education["credential"], "education credential")
        optional_string(education["institution"], "education institution")
        optional_string(education["year"], "education year")
    # Certifications are repaired, never a reason to reject the run: one
    # oddly shaped entry (a bare string, a missing issuer, a source such as
    # "chat") used to throw away the whole profile, so the certification the
    # candidate had just mentioned never reached the profile.
    display["certifications"] = _repair_certifications(display.get("certifications"))

    if not isinstance(payload["semantic_documents"], list):
        raise ValueError("profile writer semantic documents must be a list")
    for document in payload["semantic_documents"]:
        if isinstance(document, dict):
            document.setdefault("ref", None)
            if document["ref"]:
                document.setdefault("type", "role")  # only roles have a ref
        document = required(document, ("type", "ref", "text"), "semantic document")
        if document["type"] not in _DOCUMENT_TYPES:
            raise ValueError("profile writer semantic document type is invalid")
        optional_string(document["ref"], "semantic document ref")
        string(document["text"], "semantic document text")

    if not isinstance(payload["to_confirm"], list) or len(payload["to_confirm"]) > 3:
        raise ValueError(
            "profile writer to_confirm must be a list of at most three items"
        )
    for item in payload["to_confirm"]:
        item = required(item, ("kind", "ask", "why"), "confirmation")
        if item["kind"] not in _CONFIRM_KINDS:
            raise ValueError("profile writer confirmation kind is invalid")
        string(item["ask"], "confirmation ask")
        string(item["why"], "confirmation why")
    string_list(payload["change_summary"], "change summary")

    filters = required(
        payload["filters"],
        (
            "base_location",
            "work_modes",
            "target_countries",
            "work_authorization",
            "licences",
            "salary",
            "availability_text",
            "available_in_weeks",
            "employment_types",
            "current_level",
            "target_levels",
            "target_titles",
            "industries",
            "search_context",
        ),
        "filters",
    )
    relocation = filters.get("willing_to_relocate")
    if relocation is not None and not isinstance(relocation, bool):
        raise ValueError("profile writer relocation must be boolean or null")
    filters["willing_to_relocate"] = relocation
    base = required(
        filters["base_location"], ("city", "region", "country"), "base location"
    )
    for key in ("city", "region", "country"):
        optional_string(base[key], f"base location {key}")
    filters["work_modes"] = _enum_list(filters["work_modes"], _WORK_MODES, "work modes")
    filters["employment_types"] = _enum_list(
        filters["employment_types"], _EMPLOYMENT_TYPES, "employment types"
    )
    filters["target_levels"] = _enum_list(
        filters["target_levels"], _LEVELS, "target levels"
    )
    level = (
        _enum_token(filters["current_level"])
        if filters["current_level"] is not None
        else None
    )
    filters["current_level"] = level if level in _LEVELS else None
    for key in ("target_countries", "target_titles", "industries"):
        string_list(filters[key], key)
    for key in ("availability_text", "search_context"):
        optional_string(filters[key], key)
    weeks = filters["available_in_weeks"]
    if weeks is not None and (
        isinstance(weeks, bool) or not isinstance(weeks, (int, float))
    ):
        raise ValueError("profile writer available_in_weeks must be a number or null")
    if isinstance(weeks, float):
        filters["available_in_weeks"] = int(round(weeks))
    salary = required(
        filters["salary"],
        ("min", "max", "currency", "period", "flexible", "stated_as"),
        "salary",
    )
    for key in ("min", "max"):
        if salary[key] is not None and (
            isinstance(salary[key], bool) or not isinstance(salary[key], (int, float))
        ):
            raise ValueError(f"profile writer salary {key} must be a number or null")
    optional_string(salary["currency"], "salary currency")
    optional_string(salary["stated_as"], "salary stated_as")
    period = _enum_token(salary["period"]) if salary["period"] is not None else None
    salary["period"] = period if period in _SALARY_PERIODS else None
    if salary["flexible"] is not None and not isinstance(salary["flexible"], bool):
        raise ValueError("profile writer salary flexible must be true, false or null")
    if not isinstance(filters["work_authorization"], list) or not isinstance(
        filters["licences"], list
    ):
        raise ValueError("profile writer authorization and licences must be lists")
    for authorization in filters["work_authorization"]:
        authorization = required(
            authorization, ("country", "status", "detail"), "work authorization"
        )
        string(authorization["country"], "authorization country")
        optional_string(authorization["detail"], "authorization detail")
        if authorization["status"] not in _AUTH_STATUS:
            authorization["status"] = "unknown"
    for licence in filters["licences"]:
        licence = required(licence, ("name", "region", "status"), "licence")
        string(licence["name"], "licence name")
        optional_string(licence["region"], "licence region")
        if licence["status"] not in _LICENCE_STATUS:
            licence["status"] = "unknown"
    return payload


def _writing_key(value: Any) -> str:
    """Create a conservative key for duplicate prose detection."""
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


MAX_ROLE_BULLETS = 3
MAX_EXPERIENCE_LINE_WORDS = 30
# A line longer than this keeps only its first sentence.
MAX_EXPERIENCE_LINE_SOFT_WORDS = 22


def _concise_line(value: Any) -> Any:
    """Keep an experience line to one short sentence, never a paragraph.

    The writer is asked for lines of at most 18 words. When it still returns a
    paragraph (usually a copied resume block), keep its first sentence; if that
    sentence is itself long, cut it at the last clause break inside the limit.
    The line is never cut mid-clause.
    """
    if not isinstance(value, str):
        return value
    line = re.sub(r"\s+", " ", value).strip()
    if len(line.split()) <= MAX_EXPERIENCE_LINE_SOFT_WORDS:
        return line
    first = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", line, maxsplit=1)[0]
    if len(first.split()) <= MAX_EXPERIENCE_LINE_WORDS:
        return first
    words = first.split()
    head = " ".join(words[:MAX_EXPERIENCE_LINE_WORDS])
    cut = max(head.rfind(","), head.rfind(";"), head.rfind(" - "))
    if cut > 0 and len(head[:cut].split()) >= 6:
        return head[:cut].rstrip(" ,;-") + "."
    return first


concise_line = _concise_line


def _sanitize_experience_writing(experience: list[dict[str, Any]]) -> None:
    """Remove repeated or overlong scope/bullet prose before the profile is persisted.

    The LLM is instructed to avoid repetition and long lines, but this boundary
    is also deterministic so duplicated or paragraph-sized resume text cannot
    leak into the profile when the model echoes its input.
    """
    for role in experience:
        if not isinstance(role, dict):
            continue
        role["scope"] = _concise_line(role.get("scope"))
        scope_key = _writing_key(role.get("scope"))
        seen: set[str] = set()
        clean_bullets: list[dict[str, Any]] = []
        for bullet in role.get("bullets") or []:
            if not isinstance(bullet, dict):
                continue
            text = _concise_line(str(bullet.get("text") or "").strip())
            key = _writing_key(text)
            if not key or key == scope_key or key in seen:
                continue
            seen.add(key)
            clean_bullets.append({**bullet, "text": text})
        role["bullets"] = clean_bullets[:MAX_ROLE_BULLETS]


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


def _response_meta(response: Any) -> tuple[str, str | None]:
    try:
        choice = response.choices[0]
        return choice.message.content or "", getattr(choice, "finish_reason", None)
    except (AttributeError, IndexError, TypeError):
        return "", None


async def run_analyst(
    client: Any, model: str, inputs: dict[str, Any]
) -> dict[str, Any]:
    """Run the analyst with the documented settings; raise if no valid result.

    Callers keep the last good result on failure, as the chat setup requires.
    """
    message = format_analyst_message(inputs)
    logger.info(
        "[eve-ai] analyst_start model=%s chars=%d",
        model,
        len(message),
    )
    last_error: Exception | None = None
    response_format: dict[str, Any] = ANALYST_SCHEMA
    for attempt in range(2):
        response = None
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": ANALYST_PROMPT},
                    {"role": "user", "content": message},
                ],
                temperature=0.2,
                max_tokens=1200 if attempt == 0 else 2400,
                reasoning_effort=None,
                response_format=response_format,
            )
            analyst = AnalystResult.model_validate(_json_content(response))
            meter = meter_from_analyst(analyst)
        except Exception as error:  # provider, parse and validation failures alike
            last_error = error
            raw, finish_reason = (
                _response_meta(response) if response is not None else ("", None)
            )
            logger.warning(
                "[eve-ai] analyst_output_invalid attempt=%d finish_reason=%s "
                "chars=%d sha=%s error=%s",
                attempt + 1,
                finish_reason,
                len(raw),
                _fingerprint(raw),
                type(error).__name__,
            )
            # Strict json_schema may be refused by the provider; the documented
            # fallback is json_object plus our own validation.
            response_format = {"type": "json_object"}
            continue
        logger.info(
            "[eve-ai] analyst_success percent=%s label=%s roles_open=%s visible_to_adam=%s levels=%s",
            meter["percent"],
            meter["label"],
            meter["roles_open"],
            meter["visible_to_adam"],
            ",".join(
                f"{item.id}:r{item.resume_level}/c{item.conversation_level}"
                for item in analyst.dimensions
            ),
        )
        return {"analyst": analyst.model_dump(mode="json"), "meter": meter}
    raise ValueError("analyst returned no valid result") from last_error


# In strict mode Sarvam pads its JSON with whitespace, and on a full profile it
# often writes blank lines until it runs out of room (finish_reason=length at
# 19k-65k chars, 25-60 seconds lost). Plain JSON mode with the shape in the
# prompt is compact and right about five times in six, so it goes first and
# second; strict mode is the last resort. Our own validation checks them all.
WRITER_MAX_TOKENS = (12000, 16000, 16000)


def shape_in_words(schema: dict[str, Any]) -> str:
    """The exact JSON shape, for a call without the provider's strict mode.

    Plain JSON mode only knows the shape it is told: without this it wraps the
    profile in keys of its own.
    """
    return (
        "\n\n# Exact output shape\nReturn one JSON object that matches this JSON "
        "Schema: the same keys at the same level, every required key present, no "
        "other keys, and no wrapper around it. Use null or an empty list where "
        "you have nothing.\n"
        + json.dumps(schema["json_schema"]["schema"], separators=(",", ":"))
    )


ROLE_EVALUATION_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "eve_role_evaluation",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "role": {"type": "string"},
                "competencies": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "importance": {
                                "type": "string",
                                "enum": ["required", "preferred"],
                            },
                            "evidence_expected": {"type": "string"},
                        },
                        "required": ["name", "importance", "evidence_expected"],
                        "additionalProperties": False,
                    },
                },
                "demonstrated": {"type": "array", "items": {"type": "string"}},
                "missing": {"type": "array", "items": {"type": "string"}},
                "partially_demonstrated": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "underrepresented": {"type": "array", "items": {"type": "string"}},
                "questions": {"type": "array", "items": {"type": "string"}},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "evidence_fingerprint": {"type": "string"},
            },
            "required": [
                "role",
                "competencies",
                "demonstrated",
                "missing",
                "partially_demonstrated",
                "underrepresented",
                "questions",
                "confidence",
                "evidence_fingerprint",
            ],
            "additionalProperties": False,
        },
    },
}


async def run_role_evaluation(
    client: Any, model: str, inputs: dict[str, Any]
) -> dict[str, Any]:
    """Generate one validated role snapshot; callers retain the prior snapshot on failure."""
    from app.profile.role_evaluation import RoleEvaluation

    role = str(inputs.get("PRIMARY_TARGET_ROLE") or "").strip()
    fingerprint = str(inputs.get("ROLE_EVIDENCE_FINGERPRINT") or "").strip()
    if not role or not fingerprint:
        raise ValueError("primary target role is unavailable")
    message = json.dumps(
        {
            "primary_target_role": role,
            "evidence_fingerprint": fingerprint,
            "candidate_evidence": inputs.get("ROLE_CANDIDATE_EVIDENCE") or {},
        },
        ensure_ascii=False,
        default=str,
    )
    response = await client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": _prompts.ROLE_EVALUATION_PROMPT},
            {"role": "user", "content": message},
        ],
        temperature=0.1,
        max_tokens=1800,
        reasoning_effort=None,
        response_format=ROLE_EVALUATION_SCHEMA,
    )
    payload = RoleEvaluation.model_validate(_json_content(response))
    if (
        payload.role.casefold() != role.casefold()
        or payload.evidence_fingerprint != fingerprint
    ):
        raise ValueError("role evaluation identity mismatch")
    return payload.model_dump(mode="json")


async def run_writer(client: Any, model: str, inputs: dict[str, Any]) -> dict[str, Any]:
    """Run the profile writer; raise if the output is not a complete, valid profile.

    Raw model output is never logged because it contains candidate data; only
    its length and a short fingerprint are recorded. Callers keep the previous
    profile when this raises.
    """
    message = format_writer_message(inputs)
    logger.info("[eve-ai] writer_start model=%s chars=%d", model, len(message))
    last_error: Exception | None = None
    feedback = ""
    for attempt, max_tokens in enumerate(WRITER_MAX_TOKENS):
        strict = attempt == len(WRITER_MAX_TOKENS) - 1
        response = None
        payload: dict[str, Any] | None = None
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=[
                    {
                        "role": "system",
                        "content": WRITER_PROMPT
                        if strict
                        else WRITER_PROMPT + shape_in_words(WRITER_SCHEMA),
                    },
                    {"role": "user", "content": message + feedback},
                ],
                temperature=0.2,
                max_tokens=max_tokens,
                reasoning_effort=None,
                response_format=WRITER_SCHEMA if strict else {"type": "json_object"},
            )
            payload = _json_content(response)
            payload = _validate_writer_shape(payload)
            result = ProfileWriterResult.model_validate(payload).model_dump(mode="json")
        except Exception as error:  # provider, parse and validation failures alike
            last_error = error
            if type(error) is ValueError:  # our own check, which names no content
                feedback = (
                    "\n\nYour last answer could not be used: "
                    f"{error}. Return the whole object again with that fixed."
                )
            raw, finish_reason = (
                _response_meta(response) if response is not None else ("", None)
            )
            logger.warning(
                "[eve-ai] writer_output_invalid attempt=%d finish_reason=%s "
                "chars=%d sha=%s error=%s detail=%s diagnostics=%s",
                attempt + 1,
                finish_reason,
                len(raw),
                _fingerprint(raw),
                type(error).__name__,
                str(error)[:200],
                _writer_schema_diagnostics(payload)
                if isinstance(payload, dict)
                else {},
            )
            continue
        logger.info(
            "[eve-ai] writer_success experience=%d skills=%d documents=%d confirmations=%d changes=%d",
            len(result["display"]["experience"]),
            len(result["display"]["skills"]),
            len(result["semantic_documents"]),
            len(result["to_confirm"]),
            len(result["change_summary"]),
        )
        return result
    raise ValueError("profile writer returned no valid profile") from last_error

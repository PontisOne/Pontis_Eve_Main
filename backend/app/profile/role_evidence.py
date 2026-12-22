"""Per-role evidence for the profile writer: resume roles plus what the call added.

The resume is the backbone of a candidate's experience: its roles give the
title, company and dates. The voice call usually retells those same jobs with
more detail (tools, scale, results). This module pairs each resume role with
the call details about it, so the writer condenses both sources into one set
of short bullets per role instead of matching a long transcript on its own.

After the writer runs, ``enforce_resume_periods`` puts the resume dates back on
every role that matches a resume role, so the call can never change a period.
Chat commands are re-applied after the writer saves (``command_service``), so
an explicit chat edit still wins over both.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

# Call points are capped; resume points never are, so every resume line
# reaches the writer and the profile's "full resume details" view.
MAX_POINTS_PER_SOURCE = 8
MAX_POINT_CHARS = 300

_LEGAL_SUFFIXES = {
    "pvt",
    "private",
    "ltd",
    "limited",
    "inc",
    "llc",
    "llp",
    "corp",
    "corporation",
    "co",
    "company",
    "plc",
    "gmbh",
}
_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_PRESENT_WORDS = {
    "present",
    "current",
    "currently",
    "now",
    "ongoing",
    "till date",
    "to date",
    "today",
}
_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "that",
    "this",
    "from",
    "into",
    "over",
    "using",
    "used",
    "work",
    "worked",
    "working",
    "team",
    "teams",
    "role",
    "also",
    "were",
    "have",
    "having",
    "their",
    "they",
    "them",
    "about",
    "across",
    "while",
    "which",
    "where",
    "when",
    "will",
    "would",
    "could",
    "should",
    "candidate",
    "company",
    "responsible",
    "various",
    "different",
    "multiple",
    "other",
}


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    return value if isinstance(value, list) else []


def _text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _key(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", _text(value).lower()))


def _company_key(value: Any) -> str:
    words = [word for word in _key(value).split() if word not in _LEGAL_SUFFIXES]
    return " ".join(words)


def _field(item: dict[str, Any], *names: str) -> str:
    for name in names:
        value = _text(item.get(name))
        if value:
            return value
    return ""


def voice_fingerprint(transcript: str) -> str:
    """Identify the voice transcript the writer last absorbed."""
    normalized = re.sub(r"\s+", " ", transcript or "").strip().casefold()
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()[:16]


def normalize_period(value: Any) -> str | None:
    """Return a resume date in the writer's format (YYYY-MM, YYYY or present)."""
    text_value = _text(value).lower().strip(" .")
    if not text_value:
        return None
    if text_value in _PRESENT_WORDS or any(
        text_value.startswith(word) for word in ("present", "current", "till")
    ):
        return "present"
    match = re.fullmatch(r"(\d{4})[-/.](\d{1,2})(?:[-/.]\d{1,2})?", text_value)
    if match and 1 <= int(match.group(2)) <= 12:
        return f"{match.group(1)}-{int(match.group(2)):02d}"
    match = re.fullmatch(r"(\d{1,2})[-/.](\d{4})", text_value)
    if match and 1 <= int(match.group(1)) <= 12:
        return f"{match.group(2)}-{int(match.group(1)):02d}"
    match = re.fullmatch(r"([a-z]+)[\s,'.-]*(\d{4})", text_value)
    if match:
        month = _MONTHS.get(match.group(1)[:4]) or _MONTHS.get(match.group(1)[:3])
        if month:
            return f"{match.group(2)}-{month:02d}"
    match = re.fullmatch(r"(\d{4})", text_value)
    if match:
        return match.group(1)
    return None


def _split_period(item: dict[str, Any]) -> tuple[str | None, str | None]:
    start = normalize_period(_field(item, "start_date", "startDate", "start"))
    end = normalize_period(_field(item, "end_date", "endDate", "end"))
    if start is None and end is None:
        dates = _field(item, "dates", "duration")
        parts = re.split(r"\s+(?:-|–|—|to)\s+|\s*[–—]\s*", dates, maxsplit=1)
        if len(parts) == 2:
            start, end = normalize_period(parts[0]), normalize_period(parts[1])
    return start, end


def _points(
    description: Any, limit: int | None = MAX_POINTS_PER_SOURCE
) -> list[str]:
    """Split a description into separate short facts; ``limit`` None keeps all."""
    if isinstance(description, list):
        description = "\n".join(_text(item) for item in description)
    raw = str(description or "")
    pieces = re.split(
        r"\n+|(?<=[.!?])\s+(?=[A-Z])|\s*[•▪●◦]\s*|^\s*[-*]\s+", raw, flags=re.M
    )
    points: list[str] = []
    seen: set[str] = set()
    for piece in pieces:
        point = _text(piece).strip("-*• ")
        key = _key(point)
        if len(key) < 8 or key in seen:
            continue
        seen.add(key)
        points.append(point[:MAX_POINT_CHARS])
        if limit is not None and len(points) >= limit:
            break
    return points


def _role(
    item: dict[str, Any], limit: int | None = MAX_POINTS_PER_SOURCE
) -> dict[str, Any]:
    start, end = _split_period(item)
    return {
        "title": _field(item, "title", "role", "position"),
        "company": _field(item, "company", "company_name", "employer"),
        "start": start,
        "end": end,
        "points": _points(item.get("description") or item.get("summary"), limit),
    }


def _same_role(resume: dict[str, Any], other: dict[str, Any]) -> int:
    """Score how well a role matches a resume role; 0 means no match."""
    resume_company, other_company = (
        _company_key(resume["company"]),
        _company_key(other["company"]),
    )
    resume_title, other_title = _key(resume["title"]), _key(other["title"])
    title_match = bool(resume_title and other_title) and (
        resume_title == other_title
        or resume_title in other_title
        or other_title in resume_title
    )
    if resume_company and other_company:
        if resume_company == other_company:
            return 3 if title_match else 2
        if min(len(resume_company), len(other_company)) >= 3 and (
            resume_company in other_company or other_company in resume_company
        ):
            return 2 if title_match else 1
        return 0
    return 1 if title_match else 0


def resume_roles(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """The candidate's resume roles, including edits saved to the parsed resume."""
    parsed = _as_dict(candidate.get("parsed_resume_json"))
    records = _as_list(parsed.get("work_experience"))
    if not records:
        records = _as_list(candidate.get("work_experience"))
    roles = [_role(item, None) for item in records if isinstance(item, dict)]
    return [role for role in roles if role["title"] or role["company"]]


def resume_points_for(
    role: dict[str, Any], resumes: list[dict[str, Any]]
) -> list[str]:
    """Every resume point of the resume role that best matches ``role``."""
    candidate = {"title": _text(role.get("title")), "company": _text(role.get("company"))}
    best, best_score = None, 0
    for resume in resumes:
        score = _same_role(resume, candidate)
        if score > best_score:
            best, best_score = resume, score
    return list(best["points"]) if best else []


def call_roles(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """Roles the voice-call extraction captured, aligned to resume names."""
    raw = _as_dict(candidate.get("raw_data"))
    summary = _as_dict(raw.get("voice_intake_summary"))
    roles = [
        _role(item)
        for item in _as_list(summary.get("work_experience"))
        if isinstance(item, dict)
    ]
    return [role for role in roles if role["title"] or role["company"]]


def build_role_evidence(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """Pair each resume role with the call details about the same job.

    A call role that matches no resume role is listed after the resume roles
    with ``source`` "call"; the writer adds it only under rule 10a.
    """
    resumes = resume_roles(candidate)
    evidence = [
        {
            "source": "resume",
            "title": role["title"],
            "company": role["company"],
            "start": role["start"],
            "end": role["end"],
            "resume_points": role["points"],
            "call_points": [],
        }
        for role in resumes
    ]
    for call in call_roles(candidate):
        scores = [_same_role(resume, call) for resume in resumes]
        best = max(scores, default=0)
        if best > 0:
            target = evidence[scores.index(best)]
            known = {_key(point) for point in target["call_points"]}
            for point in call["points"]:
                if (
                    _key(point) not in known
                    and len(target["call_points"]) < MAX_POINTS_PER_SOURCE
                ):
                    target["call_points"].append(point)
                    known.add(_key(point))
            continue
        evidence.append(
            {
                "source": "call",
                "title": call["title"],
                "company": call["company"],
                "start": call["start"],
                "end": call["end"],
                "resume_points": [],
                "call_points": call["points"],
            }
        )
    return evidence


def format_role_evidence(evidence: list[dict[str, Any]]) -> str:
    """Render role evidence as compact plain text for the writer message."""
    blocks: list[str] = []
    for number, role in enumerate(evidence, start=1):
        period = (
            " to ".join(part for part in (role.get("start"), role.get("end")) if part)
            or "dates not stated"
        )
        header = (
            f"Role {number} ({role['source']}): {role['title'] or 'title not stated'}"
            f" | {role['company'] or 'company not stated'} | {period}"
        )
        lines = [header]
        for label, key in (("Resume", "resume_points"), ("Call", "call_points")):
            for point in role.get(key) or []:
                lines.append(f"- {label}: {point}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _matching_evidence(
    role: dict[str, Any], evidence: list[dict[str, Any]]
) -> dict[str, Any] | None:
    candidate = {
        "title": _text(role.get("title")),
        "company": _text(role.get("company")),
    }
    best, best_score = None, 0
    for item in evidence:
        if item.get("source") != "resume":
            continue
        score = _same_role(item, candidate)
        if score > best_score:
            best, best_score = item, score
    return best


def enforce_resume_periods(
    writer: dict[str, Any], evidence: list[dict[str, Any]]
) -> list[str]:
    """Copy resume dates onto matching writer roles; return the roles changed."""
    changed: list[str] = []
    display = writer.get("display") if isinstance(writer, dict) else None
    for role in (display or {}).get("experience") or []:
        if not isinstance(role, dict):
            continue
        match = _matching_evidence(role, evidence)
        if match is None:
            continue
        touched = False
        for field in ("start", "end"):
            resume_value = match.get(field)
            if resume_value and role.get(field) != resume_value:
                role[field] = resume_value
                touched = True
        if touched:
            changed.append(_text(role.get("company")) or _text(role.get("title")))
    return changed


def _tokens(text_value: str) -> set[str]:
    return {
        word
        for word in re.findall(r"[a-z0-9+#.]+", text_value.lower())
        if len(word) >= 4 and word not in _STOPWORDS
    }


def _written_role(
    item: dict[str, Any], roles: list[dict[str, Any]]
) -> dict[str, Any] | None:
    return next(
        (
            role
            for role in roles
            if _same_role(
                item,
                {
                    "title": _text(role.get("title")),
                    "company": _text(role.get("company")),
                },
            )
        ),
        None,
    )


def _written_text(role: dict[str, Any]) -> str:
    return " ".join(
        [_text(role.get("scope"))]
        + [
            _text(bullet.get("text") if isinstance(bullet, dict) else bullet)
            for bullet in role.get("bullets") or []
        ]
    )


def add_missing_call_points(
    writer: dict[str, Any],
    evidence: list[dict[str, Any]],
    *,
    shorten: Any = None,
    max_bullets: int = 3,
) -> list[str]:
    """Put call details into roles the writer left them out of; return those roles.

    The writer is asked to merge resume and call points itself. When it still
    drops everything the call added for a role, the first call point that adds
    something new becomes a bullet of that role, so the call is never lost.
    A full role swaps its last bullet for it, keeping the bullet cap.
    """
    display = writer.get("display") if isinstance(writer, dict) else None
    roles = [
        role
        for role in (display or {}).get("experience") or []
        if isinstance(role, dict)
    ]
    filled: list[str] = []
    for item in evidence:
        if item.get("source") != "resume" or not item.get("call_points"):
            continue
        written = _written_role(item, roles)
        if written is None:
            continue
        resume_words = _tokens(" ".join(item.get("resume_points") or []))
        call_words = _tokens(" ".join(item["call_points"])) - resume_words
        if not call_words or call_words & _tokens(_written_text(written)):
            continue
        point = next(
            (p for p in item["call_points"] if _tokens(p) - resume_words), None
        )
        if point is None:
            continue
        text_value = shorten(point) if callable(shorten) else point
        bullet = {
            "text": text_value,
            "number_status": "stated" if re.search(r"\d", text_value) else "none",
        }
        bullets = [b for b in written.get("bullets") or [] if isinstance(b, dict)]
        if len(bullets) >= max_bullets:
            bullets = bullets[: max_bullets - 1]
        bullets.append(bullet)
        written["bullets"] = bullets
        filled.append(
            " at ".join(part for part in (item["title"], item["company"]) if part)
        )
    return filled


def add_missing_resume_roles(
    writer: dict[str, Any],
    evidence: list[dict[str, Any]],
    *,
    shorten: Any = None,
    max_bullets: int = 3,
) -> list[str]:
    """Add every resume role the writer left out; return the roles added.

    A resume role is never dropped from the profile by the model: the
    candidate removes a role through the chat, and that removal is an override
    re-applied on every save, so it still wins. The added role keeps its
    resume title, company and period, with its first resume points as bullets.
    """
    display = writer.get("display") if isinstance(writer, dict) else None
    if not isinstance(display, dict):
        return []
    experience = display.get("experience")
    if not isinstance(experience, list):
        experience = display["experience"] = []
    roles = [role for role in experience if isinstance(role, dict)]
    added: list[str] = []
    for item in evidence:
        if item.get("source") != "resume" or _written_role(item, roles) is not None:
            continue
        bullets = []
        for point in (item.get("resume_points") or [])[:max_bullets]:
            text_value = shorten(point) if callable(shorten) else point
            bullets.append(
                {
                    "text": text_value,
                    "number_status": "stated" if re.search(r"\d", text_value) else "none",
                }
            )
        role = {
            "kind": "job",
            "title": item.get("title") or "",
            "equivalent_titles": [],
            "company": item.get("company") or "",
            "start": item.get("start"),
            "end": item.get("end"),
            "location": None,
            "industry": None,
            "scope": None,
            "bullets": bullets,
            "skills_used": [],
            "counts_toward_experience": "yes",
        }
        experience.append(role)
        roles.append(role)
        added.append(" at ".join(part for part in (role["title"], role["company"]) if part))
    if added:
        # Newest first (YYYY-MM sorts as text); current roles lead.
        experience.sort(
            key=lambda role: str(_as_dict(role).get("start") or ""), reverse=True
        )
        experience.sort(
            key=lambda role: _as_dict(role).get("end") not in (None, "", "present")
        )
    return added


def roles_missing_call_details(
    writer: dict[str, Any], evidence: list[dict[str, Any]]
) -> list[str]:
    """Name resume roles whose call details the writer left out entirely.

    A role counts as covered when its scope or bullets share at least one
    distinctive word with the call points (a word the resume points for that
    role do not already contain). A call that added nothing new is covered.
    """
    display = writer.get("display") if isinstance(writer, dict) else None
    roles = [
        role
        for role in (display or {}).get("experience") or []
        if isinstance(role, dict)
    ]
    missing: list[str] = []
    for item in evidence:
        if item.get("source") != "resume" or not item.get("call_points"):
            continue
        resume_words = _tokens(" ".join(item.get("resume_points") or []))
        call_words = _tokens(" ".join(item["call_points"])) - resume_words
        if not call_words:
            continue
        written = _written_role(item, roles)
        if written is None:
            continue
        if not (_tokens(_written_text(written)) & call_words):
            missing.append(
                " at ".join(part for part in (item["title"], item["company"]) if part)
            )
    return missing

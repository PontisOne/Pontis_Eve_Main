"""What changed when a candidate replaced their resume, and what Eve asks.

When a new resume replaces the old one:

1. ``compare`` finds what is new or gone: roles, lines inside a role, title
   and date changes, skills, certifications, education and projects.
2. The new details go into the profile through the normal profile writer run
   (a new resume rebuilds experience from the resume and the voice call).
3. Nothing is lost silently. A role or skill missing from the new resume stays
   on the profile (``keep_unconfirmed``) until the candidate tells Eve to
   remove it; that chat edit is an override, so it wins on every later save.
4. Eve opens the chat with a short note about the new resume and, over the
   next messages, asks about the new things one at a time (``note``).

The comparison is stored in ``raw_data["resume_update"]`` and every change in
it is written to the change history.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from app.profile import change_log

logger = logging.getLogger(__name__)

KEY = "resume_update"
NOTE_HEADING = "# The candidate replaced their resume"
# After this many chat replies the note about the new resume is dropped.
MAX_TURNS = 8

_LIST_FIELDS = {
    "skills": "skills",
    "certifications": "certifications",
}


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _key(value: Any) -> str:
    return " ".join(re.sub(r"[^a-z0-9+#]+", " ", str(value or "").casefold()).split())


def _name(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("name") or item.get("title") or "").strip()
    return str(item or "").strip()


def snapshot(row: dict[str, Any]) -> dict[str, Any]:
    """The candidate's resume facts before the replacement."""
    parsed = _as_dict(row.get("parsed_resume_json"))
    raw = _as_dict(row.get("raw_data"))
    return {
        "work_experience": _as_list(parsed.get("work_experience"))
        or _as_list(row.get("work_experience")),
        "skills": _as_list(parsed.get("skills")) or _as_list(row.get("skills")),
        "education": _as_list(parsed.get("education"))
        or _as_list(row.get("education")),
        "certifications": _as_list(parsed.get("certifications"))
        or _as_list(raw.get("certifications")),
        "projects": _as_list(parsed.get("projects")) or _as_list(raw.get("projects")),
    }


# ---------------------------------------------------------------------------
# Comparing two resumes
# ---------------------------------------------------------------------------


def _role(item: Any) -> dict[str, str]:
    item = item if isinstance(item, dict) else {}
    return {
        "title": str(item.get("title") or item.get("role") or "").strip(),
        "company": str(item.get("company") or item.get("company_name") or "").strip(),
        "start": str(item.get("start_date") or item.get("start") or "").strip(),
        "end": str(item.get("end_date") or item.get("end") or "").strip(),
    }


def _role_label(role: dict[str, str]) -> str:
    if role["title"] and role["company"]:
        return f"{role['title']} at {role['company']}"
    return role["title"] or role["company"]


def _lines(item: Any) -> list[str]:
    description = ""
    if isinstance(item, dict):
        description = str(item.get("description") or "")
        bullets = item.get("bullets") or item.get("responsibilities")
        if isinstance(bullets, list):
            description += "\n" + "\n".join(str(bullet) for bullet in bullets)
    parts = re.split(r"\n|•|▪|●|(?<=[.;])\s+(?=[A-Z])|^\s*[-*]\s+", description)
    lines = []
    for part in parts:
        line = " ".join(str(part or "").strip(" -*•\t").split())
        if len(line) >= 12:
            lines.append(line)
    return lines


def _words(line: str) -> set[str]:
    return {word for word in _key(line).split() if len(word) > 2}


def _is_known_line(line: str, known: list[str]) -> bool:
    words = _words(line)
    if not words:
        return True
    for other in known:
        other_words = _words(other)
        if not other_words:
            continue
        overlap = len(words & other_words) / len(words | other_words)
        if overlap >= 0.7:
            return True
    return False


def _match_roles(
    old: list[Any], new: list[Any]
) -> tuple[list[tuple[Any, Any]], list[Any], list[Any]]:
    """Pair roles by company and title, then by company alone."""
    unmatched_old = list(old)
    pairs: list[tuple[Any, Any]] = []
    unmatched_new: list[Any] = []
    for exact in (True, False):
        remaining_new = unmatched_new if not exact else list(new)
        unmatched_new = []
        for item in remaining_new:
            role = _role(item)
            found = None
            for candidate in unmatched_old:
                other = _role(candidate)
                same_company = _key(role["company"]) == _key(other["company"])
                same_title = _key(role["title"]) == _key(other["title"])
                if (
                    (same_company and same_title)
                    if exact
                    else (same_company and _key(role["company"]))
                ):
                    found = candidate
                    break
            if found is None:
                unmatched_new.append(item)
            else:
                unmatched_old.remove(found)
                pairs.append((found, item))
    return pairs, unmatched_new, unmatched_old


def _names_added(old: list[Any], new: list[Any]) -> list[str]:
    had = {_key(_name(item)) for item in old}
    result = []
    for item in new:
        name = _name(item)
        if name and _key(name) not in had and name not in result:
            result.append(name)
    return result


def _education_label(item: Any) -> str:
    item = item if isinstance(item, dict) else {"degree": item}
    degree = str(item.get("degree") or "").strip()
    institution = str(item.get("institution") or "").strip()
    return (
        f"{degree} at {institution}"
        if degree and institution
        else degree or institution
    )


def compare(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """What the new resume adds, changes or no longer has."""
    old_roles = _as_list(old.get("work_experience"))
    new_roles = _as_list(new.get("work_experience"))
    pairs, added_roles, removed_roles = _match_roles(old_roles, new_roles)
    role_updates = []
    for before, after in pairs:
        old_role, new_role = _role(before), _role(after)
        known = _lines(before)
        new_lines = [line for line in _lines(after) if not _is_known_line(line, known)]
        update: dict[str, Any] = {"role": _role_label(new_role)}
        if new_lines:
            update["new_lines"] = new_lines[:5]
        if old_role["title"] and _key(old_role["title"]) != _key(new_role["title"]):
            update["title_from"] = old_role["title"]
        if (old_role["start"], old_role["end"]) != (new_role["start"], new_role["end"]):
            if any((old_role["start"], old_role["end"])):
                update["dates_from"] = " to ".join(
                    part for part in (old_role["start"], old_role["end"]) if part
                )
                update["dates_to"] = " to ".join(
                    part for part in (new_role["start"], new_role["end"]) if part
                )
        if len(update) > 1:
            role_updates.append(update)
    return {
        "new_roles": [_role(item) for item in added_roles],
        "removed_roles": [_role(item) for item in removed_roles],
        "role_updates": role_updates,
        "new_skills": _names_added(
            _as_list(old.get("skills")), _as_list(new.get("skills"))
        ),
        "removed_skills": _names_added(
            _as_list(new.get("skills")), _as_list(old.get("skills"))
        ),
        "new_certifications": _names_added(
            _as_list(old.get("certifications")), _as_list(new.get("certifications"))
        ),
        "removed_certifications": _names_added(
            _as_list(new.get("certifications")), _as_list(old.get("certifications"))
        ),
        "new_education": [
            _education_label(item)
            for item in _as_list(new.get("education"))
            if _key(_education_label(item))
            not in {_key(_education_label(o)) for o in _as_list(old.get("education"))}
        ],
        "removed_education": [
            _education_label(item)
            for item in _as_list(old.get("education"))
            if _key(_education_label(item))
            not in {_key(_education_label(n)) for n in _as_list(new.get("education"))}
        ],
        "new_projects": _names_added(
            _as_list(old.get("projects")), _as_list(new.get("projects"))
        ),
    }


def has_changes(diff: dict[str, Any]) -> bool:
    return any(diff.get(name) for name in diff)


def history(diff: dict[str, Any]) -> list[change_log.Change]:
    """The comparison as change-history entries."""
    changes: list[change_log.Change] = []
    for role in diff.get("new_roles") or []:
        changes.append(
            change_log.Change(
                "work_experience", None, role, f"New role: {_role_label(role)}"
            )
        )
    for role in diff.get("removed_roles") or []:
        changes.append(
            change_log.Change(
                "work_experience", role, None, f"Not on new resume: {_role_label(role)}"
            )
        )
    for update in diff.get("role_updates") or []:
        changes.append(
            change_log.Change(
                "work_experience", None, update, f"Updated: {update['role']}"
            )
        )
    for field, label in (
        ("skills", "skill"),
        ("certifications", "certification"),
        ("education", "education"),
        ("projects", "project"),
    ):
        for name in diff.get(f"new_{field}") or []:
            changes.append(change_log.Change(field, None, name, f"New {label}: {name}"))
        for name in diff.get(f"removed_{field}") or []:
            changes.append(
                change_log.Change(field, name, None, f"Not on new resume: {name}")
            )
    return changes


async def save(
    session_factory: Callable[[], Any],
    candidate_id: str,
    diff: dict[str, Any],
    filename: str,
) -> None:
    """Store the comparison for Eve and write it to the change history."""
    update = {
        **diff,
        "filename": filename,
        "at": datetime.now(UTC).isoformat(),
        "introduced": False,
        "turns": 0,
    }
    try:
        async with session_factory() as db:
            await db.execute(
                text("""
                    UPDATE candidates
                    SET raw_data = jsonb_set(
                        COALESCE(raw_data::jsonb, '{}'::jsonb),
                        '{resume_update}', CAST(:update AS jsonb), true)
                    WHERE id = :cid
                """),
                {"cid": candidate_id, "update": json.dumps(update, ensure_ascii=False)},
            )
            await db.commit()
    except Exception:
        logger.warning(
            "[resume-update] could not save comparison candidate=%s",
            candidate_id,
            exc_info=True,
        )
        return
    await change_log.record(
        session_factory, candidate_id, change_log.RESUME, history(diff)
    )


async def mark(
    session_factory: Callable[[], Any], candidate_id: str, *, introduced: bool = False
) -> None:
    """Count one chat reply with the note, or mark the opening as written."""
    patch = (
        "jsonb_set(raw_data::jsonb, '{resume_update,introduced}', 'true'::jsonb)"
        if introduced
        else "jsonb_set(raw_data::jsonb, '{resume_update,turns}', "
        "to_jsonb(COALESCE((raw_data::jsonb #>> '{resume_update,turns}')::int, 0) + 1))"
    )
    try:
        async with session_factory() as db:
            await db.execute(
                text(f"""
                    UPDATE candidates SET raw_data = {patch}
                    WHERE id = :cid AND raw_data::jsonb -> 'resume_update' IS NOT NULL
                """),
                {"cid": candidate_id},
            )
            await db.commit()
    except Exception:
        logger.warning(
            "[resume-update] could not update progress candidate=%s",
            candidate_id,
            exc_info=True,
        )


def pending(raw: dict[str, Any]) -> dict[str, Any] | None:
    """The comparison Eve should still talk about, if any."""
    update = _as_dict(_as_dict(raw).get(KEY))
    if not update or not has_changes(
        {
            name: value
            for name, value in update.items()
            if name.startswith(("new_", "removed_", "role_"))
        }
    ):
        return None
    if int(update.get("turns") or 0) >= MAX_TURNS:
        return None
    return update


def opening_due(raw: dict[str, Any]) -> bool:
    update = pending(raw)
    return bool(update) and not update.get("introduced")


# ---------------------------------------------------------------------------
# What Eve is told
# ---------------------------------------------------------------------------


def _join(items: list[str]) -> str:
    return "; ".join(item for item in items if item)


def summary_lines(update: dict[str, Any]) -> list[str]:
    lines = []
    if update.get("new_roles"):
        lines.append(
            "New roles: "
            + _join(
                [
                    _role_label(role)
                    + (
                        f" ({role['start']} to {role['end'] or 'present'})"
                        if role.get("start")
                        else ""
                    )
                    for role in update["new_roles"]
                ]
            )
        )
    for item in update.get("role_updates") or []:
        parts = []
        if item.get("title_from"):
            parts.append(f"title was {item['title_from']}")
        if item.get("dates_from"):
            parts.append(
                f"dates changed from {item['dates_from']} to {item['dates_to']}"
            )
        if item.get("new_lines"):
            parts.append("new lines: " + " | ".join(item["new_lines"]))
        lines.append(f"Changed in {item['role']}: " + "; ".join(parts))
    for field, label in (
        ("new_skills", "New skills"),
        ("new_certifications", "New certifications"),
        ("new_education", "New education"),
        ("new_projects", "New projects"),
    ):
        if update.get(field):
            lines.append(f"{label}: " + ", ".join(update[field]))
    removed = [
        *[_role_label(role) + " role" for role in update.get("removed_roles") or []],
        *[f"the skill {name}" for name in update.get("removed_skills") or []],
        *[
            f"the certification {name}"
            for name in update.get("removed_certifications") or []
        ],
        *[f"{name} (education)" for name in update.get("removed_education") or []],
    ]
    if removed:
        lines.append(
            "Not in the new resume, still on their profile until they confirm: "
            + _join(removed)
        )
    return lines


def note(update: dict[str, Any] | None) -> str:
    """The system note about a replaced resume, or "" when there is none."""
    if not update:
        return ""
    lines = summary_lines(update)
    if not lines:
        return ""
    return (
        f"\n\n{NOTE_HEADING}\n"
        f"They uploaded a new resume ({update.get('filename') or 'resume'}). "
        "Compared with the old one:\n- "
        + "\n- ".join(lines)
        + "\nThe new details are being added to their profile automatically; you "
        "may say so. Over the coming messages, ask about the new things one at a "
        "time, most important first: what they achieved or owned in a new role, "
        "the result behind a new line, where they used a new skill. Ask each "
        "once, skip anything they already explained, and never list everything "
        "at once. For each thing that is not in the new resume, ask once, "
        "simply, whether to remove it from their profile too; it stays unless "
        "they say yes. Answer their own questions first, as always."
    )


OPENING_INSTRUCTION = (
    "The candidate has just replaced their resume with a new one. Write your "
    "message about it: in one short line say what is new (name the single most "
    "important new thing), then ask one short question about it."
)
# When a question of Eve's is still waiting for an answer.
OPENING_INSTRUCTION_NO_QUESTION = (
    "The candidate has just replaced their resume with a new one. Write your "
    "message about it: in one short line say what is new (name the single most "
    "important new thing). Ask nothing about the resume yet."
)


# ---------------------------------------------------------------------------
# Keeping what the candidate has not agreed to remove
# ---------------------------------------------------------------------------


def _display(writer: dict[str, Any]) -> dict[str, Any]:
    display = writer.get("display")
    return display if isinstance(display, dict) else {}


def keep_unconfirmed(
    writer: dict[str, Any], previous_writer: dict[str, Any], raw: dict[str, Any]
) -> list[str]:
    """Put back roles and skills the new resume dropped; returns their names.

    The candidate removes them through the chat. That removal is an override
    re-applied on every save, so it still wins after this runs.
    """
    update = _as_dict(_as_dict(raw).get(KEY))
    display, previous = _display(writer), _display(previous_writer)
    if not update or not display or not previous:
        return []
    kept: list[str] = []
    removed_roles = update.get("removed_roles") or []
    experience = display.get("experience")
    if removed_roles and isinstance(experience, list):
        present = {
            (_key(item.get("company")), _key(item.get("title")))
            for item in experience
            if isinstance(item, dict)
        }
        for role in removed_roles:
            wanted = (_key(role.get("company")), _key(role.get("title")))
            if wanted in present:
                continue
            match = next(
                (
                    item
                    for item in _as_list(previous.get("experience"))
                    if isinstance(item, dict)
                    and (_key(item.get("company")), _key(item.get("title"))) == wanted
                ),
                None,
            )
            if match is not None:
                experience.append(copy.deepcopy(match))
                kept.append(_role_label(_role(match)))
        if kept:
            experience.sort(
                key=lambda item: str(_as_dict(item).get("start") or ""), reverse=True
            )
    removed_skills = {_key(name) for name in update.get("removed_skills") or []}
    skills = display.get("skills")
    if removed_skills and isinstance(skills, list):
        present_skills = {_key(_name(item)) for item in skills}
        for item in _as_list(previous.get("skills")):
            if _key(_name(item)) in removed_skills - present_skills:
                skills.append(copy.deepcopy(item))
                kept.append(_name(item))
    return kept

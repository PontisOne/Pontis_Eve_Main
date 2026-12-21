"""Validated, atomic additions to the candidate's living resume."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text

from app.profile import change_log
from app.profile.persistence import get_candidate_row_for_update

_MONTHS = {
    name.lower(): number
    for number, name in enumerate(
        (
            "Jan",
            "Feb",
            "Mar",
            "Apr",
            "May",
            "Jun",
            "Jul",
            "Aug",
            "Sep",
            "Oct",
            "Nov",
            "Dec",
        ),
        1,
    )
}
_MONTH_PATTERN = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{4})\b", re.I
)
_ISO_PATTERN = re.compile(r"\b(\d{4})-(0[1-9]|1[0-2])\b")
_YEAR_PATTERN = re.compile(r"\b(?:19|20)\d{2}\b")


def _month(value: Any) -> int | None:
    match = _ISO_PATTERN.search(str(value or ""))
    if match:
        return int(match[1]) * 12 + int(match[2])
    match = _MONTH_PATTERN.search(str(value or ""))
    if match:
        return int(match[2]) * 12 + _MONTHS[match[1][:3].lower()]
    return None


def _range(record: dict[str, Any]) -> tuple[int, int] | None:
    start = _month(record.get("start_date") or record.get("startDate"))
    end_value = record.get("end_date") or record.get("endDate")
    end = _month(end_value)
    if start is None:
        dates = str(record.get("dates") or "")
        found = _ISO_PATTERN.findall(dates)
        if len(found) >= 2:
            start = int(found[0][0]) * 12 + int(found[0][1])
            end = int(found[1][0]) * 12 + int(found[1][1])
        else:
            named = _MONTH_PATTERN.findall(dates)
            if len(named) >= 2:
                start = int(named[0][1]) * 12 + _MONTHS[named[0][0][:3].lower()]
                end = int(named[1][1]) * 12 + _MONTHS[named[1][0][:3].lower()]
        if start is None:
            years = _YEAR_PATTERN.findall(dates)
            if len(years) >= 2:
                start = int(years[0]) * 12 + 1
                end = int(years[1]) * 12 + 12
            elif years and "present" in dates.lower():
                start = int(years[0]) * 12 + 1
    if start is None:
        return None
    if end is None:
        end = (
            datetime.now().year * 12 + datetime.now().month
            if (
                record.get("current")
                or "present" in str(end_value or record.get("dates") or "").lower()
            )
            else None
        )
    return (start, end) if end is not None else None


def overlaps(existing: list[dict[str, Any]], start: str, end: str | None) -> list[str]:
    new_start = _month(start)
    new_end = _month(end) if end else datetime.now().year * 12 + datetime.now().month
    if new_start is None or new_end is None:
        return []
    conflicts = []
    for role in existing:
        period = _range(role)
        if period and max(new_start, period[0]) <= min(new_end, period[1]):
            conflicts.append(
                f"{role.get('title') or 'Role'} at "
                f"{role.get('company') or 'unknown company'} "
                f"({role.get('dates') or 'dates unavailable'})"
            )
    return conflicts


async def add_experience(
    candidate_id: str, entry: Any, dependencies: Any
) -> dict[str, Any]:
    persistence = dependencies.persistence
    async with persistence.session_local() as db:
        async with db.begin():
            candidate = await get_candidate_row_for_update(
                db, candidate_id, persistence
            )
            existing = candidate.get("work_experience") or []
            if isinstance(existing, str):
                existing = json.loads(existing)
            conflicts = overlaps(existing, entry.start_date, entry.end_date)
            if conflicts and not entry.overlap_explanation:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "EXPERIENCE_DATE_OVERLAP",
                        "message": (
                            "These dates overlap with existing experience. "
                            "Please explain whether the roles were concurrent "
                            "or correct the dates."
                        ),
                        "overlapping_roles": conflicts,
                    },
                )
            dates = f"{entry.start_date} - {entry.end_date or 'Present'}"
            item = {
                "title": entry.title.strip(),
                "company": entry.company.strip(),
                "start_date": entry.start_date,
                "end_date": entry.end_date or "Present",
                "dates": dates,
                "location": entry.location.strip(),
                "description": entry.description.strip(),
            }
            if entry.overlap_explanation:
                item["overlap_explanation"] = entry.overlap_explanation.strip()
            updated = [*existing, item]
            parsed = persistence.parse_raw_data(candidate.get("parsed_resume_json"))
            parsed["work_experience"] = updated
            await db.execute(
                text(
                    "UPDATE candidates SET work_experience = CAST(:work AS json), "
                    "parsed_resume_json = CAST(:parsed AS jsonb), updated_at = now() "
                    "WHERE id = :cid"
                ),
                {
                    "cid": candidate_id,
                    "work": json.dumps(updated),
                    "parsed": json.dumps(parsed),
                },
            )
            await dependencies.increment_matching_profile_revision(db, candidate_id)
    await persistence.profile_cache.invalidate(candidate_id)
    asyncio.create_task(dependencies.trigger_matching(candidate_id))
    await change_log.record(
        persistence.session_local,
        candidate_id,
        change_log.MANUAL,
        [
            change_log.Change(
                field="work_experience",
                before=existing,
                after=updated,
                label="Experience added",
                big_change=None,
            )
        ],
    )
    return {"experience": item, "overlapping_roles": conflicts}

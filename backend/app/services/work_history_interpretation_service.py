"""Shared work-history text matching and timeline analysis."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from app.services.profile_normalization_service import (
    _is_actual_job_role,
    _normalize_profile_key,
    _normalize_profile_text,
)
from app.services.profile_input_parsing_service import extract_employment_statement

_EXPERIENCE_OPEN_ENDED_MARKERS = {"present", "current", "ongoing", "now"}

def _normalize_experience_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()



def _is_open_ended_experience_value(value: Any) -> bool:
    normalized = _normalize_experience_text(value).lower()
    if not normalized:
        return False
    if normalized in _EXPERIENCE_OPEN_ENDED_MARKERS:
        return True
    return bool(re.search(r"\b(?:present|current|ongoing|now)\b", normalized, re.I))





_EXPERIENCE_TITLE_STOPWORDS = {
    "and",
    "for",
    "in",
    "of",
    "on",
    "the",
    "to",
    "with",
}

def _experience_text_tokens(value: Any) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9+#.]+", _normalize_profile_key(value))
        if token and token not in _EXPERIENCE_TITLE_STOPWORDS
    }



def _experience_text_key(value: Any) -> str:
    return re.sub(r"[^\w\s+#.]+", " ", _normalize_profile_key(value))



def _experience_text_matches(existing: Any, new: Any) -> bool:
    existing_text = _normalize_profile_text(existing)
    new_text = _normalize_profile_text(new)
    if not existing_text or not new_text:
        return False

    existing_key = _experience_text_key(existing_text)
    new_key = _experience_text_key(new_text)
    if existing_key == new_key:
        return True
    if existing_key in new_key or new_key in existing_key:
        return True

    existing_tokens = _experience_text_tokens(existing_text)
    new_tokens = _experience_text_tokens(new_text)
    if not existing_tokens or not new_tokens:
        return False

    overlap = existing_tokens & new_tokens
    smallest = min(len(existing_tokens), len(new_tokens))
    largest = max(len(existing_tokens), len(new_tokens))
    return (
        len(overlap) >= smallest
        and len(overlap) >= 2
        or (len(overlap) >= 2 and len(overlap) / largest >= 0.66)
    )



def _parse_experience_date(value: Any, role: str = "end") -> int | None:
    text = _normalize_experience_text(value)
    if not text or _is_open_ended_experience_value(text):
        return None

    if m := re.match(r"^(\d{4})$", text):
        year = int(m.group(1))
        month = 12 if role == "end" else 1
        day = 31 if role == "end" else 1
        return int(datetime(year, month, day, tzinfo=UTC).timestamp())

    for fmt in (
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%d-%m-%Y",
        "%d/%m/%Y",
        "%m-%d-%Y",
        "%m/%d/%Y",
        "%Y-%m",
        "%Y/%m",
    ):
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=UTC)
            if role == "end" and fmt in ("%Y-%m", "%Y/%m"):
                import calendar as _cal

                parsed = parsed.replace(
                    day=_cal.monthrange(parsed.year, parsed.month)[1]
                )
            return int(parsed.timestamp())
        except ValueError:
            continue

    # Handle "Month YYYY" / "Mon YYYY" (e.g. "January 2025", "Jan 2025")
    for fmt in ("%B %Y", "%b %Y"):
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=UTC)
            if role == "end":
                import calendar as _cal

                last_day = _cal.monthrange(parsed.year, parsed.month)[1]
                parsed = parsed.replace(day=last_day)
            return int(parsed.timestamp())
        except ValueError:
            continue

    if m := re.match(r"^(\d{4})[./](\d{1,2})[./](\d{1,2})$", text):
        year, month, day = map(int, m.groups())
        return int(datetime(year, month, day, tzinfo=UTC).timestamp())

    return None



def _parse_experience_window(item: dict) -> tuple[int | None, int | None, bool]:
    start = _parse_experience_date(
        item.get("start_date") or item.get("startDate"), "start"
    )
    end = _parse_experience_date(item.get("end_date") or item.get("endDate"), "end")
    open_ended = _is_open_ended_experience_value(
        item.get("end_date") or item.get("endDate")
    )

    dates_text = _normalize_experience_text(
        item.get("dates") or item.get("duration") or ""
    )
    if dates_text:
        separator = re.search(r"\s+[\u2013\u2014-]\s+", dates_text)
        if separator:
            left, right = [
                part.strip()
                for part in re.split(r"\s+[\u2013\u2014-]\s+", dates_text, maxsplit=1)
            ]
            if start is None:
                start = _parse_experience_date(left, "start")
            if right:
                if _is_open_ended_experience_value(right):
                    open_ended = True
                    end = None
                elif end is None:
                    end = _parse_experience_date(right, "end")
        else:
            if start is None:
                start = _parse_experience_date(dates_text, "start")
            if end is None and not open_ended:
                end = _parse_experience_date(dates_text, "end")
            if _is_open_ended_experience_value(dates_text):
                open_ended = True

    return start, end, open_ended



def _timeline_periods_overlap(first: dict, second: dict) -> bool:
    """Return whether two dated profile records occupy overlapping time."""
    first_start, first_end, first_open = _parse_experience_window(first)
    second_start, second_end, second_open = _parse_experience_window(second)
    if first_start is None or second_start is None:
        return False
    first_end = (
        first_end if first_end is not None else (2**63 - 1 if first_open else None)
    )
    second_end = (
        second_end if second_end is not None else (2**63 - 1 if second_open else None)
    )
    if first_end is None or second_end is None:
        return False
    return first_start <= second_end and second_start <= first_end



def _timeline_collision(
    existing: Any,
    incoming: Any,
    field: str,
) -> tuple[dict, dict] | None:
    """Find the first dated collision before a new profile record is saved."""
    existing_items = existing if isinstance(existing, list) else []
    incoming_items = incoming if isinstance(incoming, list) else []
    for new_item in incoming_items:
        if not isinstance(new_item, dict):
            continue
        for old_item in existing_items:
            if not isinstance(old_item, dict) or not _timeline_periods_overlap(
                old_item, new_item
            ):
                continue
            # Same logical record is an update/enrichment, not a collision.
            if field == "work_experience":
                same_record = _experience_text_matches(
                    old_item.get("company") or old_item.get("company_name"),
                    new_item.get("company") or new_item.get("company_name"),
                ) and _experience_text_matches(
                    old_item.get("title") or old_item.get("role"),
                    new_item.get("title") or new_item.get("role"),
                )
            else:
                same_record = _experience_text_matches(
                    old_item.get("institution") or old_item.get("school"),
                    new_item.get("institution") or new_item.get("school"),
                ) and _experience_text_matches(
                    old_item.get("degree") or old_item.get("field_of_study"),
                    new_item.get("degree") or new_item.get("field_of_study"),
                )
            if not same_record:
                return old_item, new_item
    for index, first in enumerate(incoming_items):
        if not isinstance(first, dict):
            continue
        for second in incoming_items[index + 1 :]:
            if isinstance(second, dict) and _timeline_periods_overlap(first, second):
                return first, second
    return None



def _experience_entries_compatible(existing: dict, new_item: dict) -> bool:
    existing_title = _normalize_profile_text(
        existing.get("title") or existing.get("role") or ""
    )
    new_title = _normalize_profile_text(
        new_item.get("title") or new_item.get("role") or ""
    )
    existing_company = _normalize_profile_text(
        existing.get("company") or existing.get("company_name") or ""
    )
    new_company = _normalize_profile_text(
        new_item.get("company") or new_item.get("company_name") or ""
    )

    # A named employer is part of a job's identity.  Do not use title similarity to
    # merge two records with different companies: that can attach one employer's
    # resume description to a voice-reported job at another employer.
    if existing_company and new_company:
        ec_key = _normalize_profile_key(existing_company)
        nc_key = _normalize_profile_key(new_company)
        if ec_key != nc_key:
            return False
    if (
        existing_title
        and new_title
        and not _experience_text_matches(existing_title, new_title)
    ):
        return False

    existing_start, existing_end, existing_open_ended = _parse_experience_window(
        existing
    )
    new_start, new_end, new_open_ended = _parse_experience_window(new_item)

    existing_has_dates = (
        existing_start is not None or existing_end is not None or existing_open_ended
    )
    new_has_dates = new_start is not None or new_end is not None or new_open_ended

    if not existing_has_dates or not new_has_dates:
        return True

    if (
        existing_start is not None
        and existing_end is not None
        and new_start is not None
        and new_end is not None
    ):
        return not (existing_end < new_start or new_end < existing_start)

    # Resume parsers and Voice Intake often report the same range at different
    # precision (for example, "2022 - 2024" versus "Jan 2022 - Jun 2024").
    # Do not require the normalized timestamps to be byte-for-byte equal when
    # the two complete ranges overlap.  For partial ranges, a conflicting known
    # boundary still represents a distinct stint at the same employer/role.
    if (
        existing_start is not None
        and new_start is not None
        and existing_start != new_start
    ):
        return False

    if existing_end is not None and new_end is not None and existing_end != new_end:
        return False

    return True




def _experience_match_score(existing: dict, new_item: dict) -> int:
    if not _experience_entries_compatible(existing, new_item):
        return -1

    score = 0
    existing_title = _normalize_profile_text(
        existing.get("title") or existing.get("role") or ""
    )
    new_title = _normalize_profile_text(
        new_item.get("title") or new_item.get("role") or ""
    )
    existing_company = _normalize_profile_text(
        existing.get("company") or existing.get("company_name") or ""
    )
    new_company = _normalize_profile_text(
        new_item.get("company") or new_item.get("company_name") or ""
    )

    if existing_company and new_company:
        if _experience_text_matches(existing_company, new_company):
            score += 5
        elif existing_company == new_company:
            score += 6

    if existing_title and new_title:
        if _experience_text_matches(existing_title, new_title):
            score += 5
        elif existing_title == new_title:
            score += 6

    existing_start, existing_end, existing_open_ended = _parse_experience_window(
        existing
    )
    new_start, new_end, new_open_ended = _parse_experience_window(new_item)
    if existing_start is not None and new_start is not None:
        if existing_start == new_start:
            score += 3
        else:
            score += 1
    if existing_end is not None and new_end is not None:
        if existing_end == new_end:
            score += 2
        else:
            score += 1
    if existing_open_ended and new_open_ended:
        score += 2
    if (
        existing_start is not None or existing_end is not None or existing_open_ended
    ) and (new_start is not None or new_end is not None or new_open_ended):
        score += 1

    return score



def _synthesized_experience_dates(entry: dict) -> str:
    start_label = _normalize_profile_text(
        entry.get("start_date") or entry.get("startDate")
    )
    if not start_label:
        return ""
    end_label = _normalize_profile_text(entry.get("end_date") or entry.get("endDate"))
    # Keep this ASCII because the standard ReportLab Helvetica font is used.
    return " - ".join(filter(None, [start_label, end_label or "Present"]))



def _dedupe_experience_description(value: Any) -> str:
    """Normalize whitespace and retain each repeated description fragment once."""
    text_value = _normalize_profile_text(value)
    if not text_value:
        return ""

    deduped: list[str] = []
    seen: set[str] = set()
    # Accept both normal prose and parser/LLM concatenation without whitespace
    # after the sentence terminator.  Newline bullets are handled separately so
    # distinct responsibilities remain distinct while repeats are removed.
    for fragment in re.split(r"(?<=[.!?;])\s*|\n+|(?:^|\s)[â€¢*-]\s+", text_value):
        cleaned = re.sub(r"\s+([.!?])", r"\1", _normalize_profile_text(fragment))
        key = re.sub(r"[^\w\s]+", " ", cleaned.lower())
        key = re.sub(r"\s+", " ", key).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append(cleaned)
    return " ".join(deduped)



_CHAT_EXPERIENCE_DATE = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    "jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober"
    ")?|nov(?:ember)?|dec(?:ember)?)"
    r"\s+\d{4}|\d{4}|present|current|ongoing|now"
)
_CHAT_EXPERIENCE_RANGE = re.compile(
    rf"\bfrom\s+(?P<start>{_CHAT_EXPERIENCE_DATE})\s+(?:to|until|through|till)\s+"
    rf"(?P<end>{_CHAT_EXPERIENCE_DATE})\b",
    re.IGNORECASE,
)
_CHAT_PROJECT_AT_COMPANY = re.compile(
    rf"\b(?:i\s+)?worked\s+on\s+(?P<description>.+?)\s+at\s+(?P<company>.+?)"
    rf"(?:\s+from\s+(?P<start>{_CHAT_EXPERIENCE_DATE})\s+(?:to|until|through|till)\s+"
    rf"(?P<end>{_CHAT_EXPERIENCE_DATE}))?[.!]?\s*$",
    re.IGNORECASE,
)

def _project_at_company_experience(value: str) -> dict | None:
    """Parse 'worked on X at Y [from A to B]' without inventing a role."""
    match = _CHAT_PROJECT_AT_COMPANY.search(_normalize_experience_text(value))
    if not match:
        return None
    result = {
        "company": _normalize_profile_text(match.group("company")),
        "description": _normalize_profile_text(match.group("description")),
    }
    if match.group("start"):
        result["start_date"] = _normalize_profile_text(match.group("start"))
    if match.group("end"):
        result["end_date"] = _normalize_profile_text(match.group("end"))
    return result if result["company"] and result["description"] else None

def _incomplete_new_chat_experience(
    updates: dict | None, candidate: dict | None
) -> list[str]:
    """Return missing fields for a new chat-created experience; edits may be partial."""
    if not isinstance(updates, dict) or not isinstance(
        updates.get("work_experience"), list
    ):
        return []
    existing_records = (candidate or {}).get("work_experience") or []
    for entry in updates["work_experience"]:
        if not isinstance(entry, dict):
            continue
        title = _normalize_profile_text(entry.get("title") or entry.get("role"))
        company = _normalize_profile_text(
            entry.get("company") or entry.get("company_name")
        )
        matches_existing = any(
            isinstance(saved, dict)
            and (
                not title
                or _experience_text_matches(
                    saved.get("title") or saved.get("role"), title
                )
            )
            and (
                not company
                or _experience_text_matches(
                    saved.get("company") or saved.get("company_name"), company
                )
            )
            for saved in existing_records
        )
        if matches_existing:
            continue
        start, end, open_ended = _parse_experience_window(entry)
        missing = []
        if not title:
            missing.append("job title or role")
        if not company:
            missing.append("company")
        if start is None:
            missing.append("start month/year")
        if end is None and not open_ended:
            missing.append("end month/year or confirmation that it is current")
        if missing:
            return missing
    return []


def pending_project_experience_completion(
    message: str, history: list[dict]
) -> dict | None:
    """Complete a previously clarified project-at-company experience record."""
    prior_users = [m.get("content", "") for m in history[:-1] if m.get("role") == "user"]
    original = None
    original_index = -1
    for index in range(len(prior_users) - 1, -1, -1):
        parsed = _project_at_company_experience(prior_users[index])
        if parsed:
            original, original_index = parsed, index
            break
    if not original:
        return None
    title = ""
    start_date = original.get("start_date", "")
    end_date = original.get("end_date", "")
    followups = [*prior_users[original_index + 1 :], message]
    for answer in followups:
        answer_text = _normalize_profile_text(answer)
        date_match = _CHAT_EXPERIENCE_RANGE.search(answer_text)
        if date_match:
            start_date = _normalize_profile_text(date_match.group("start"))
            end_date = _normalize_profile_text(date_match.group("end"))
        elif _is_actual_job_role(answer_text):
            title = answer_text.strip(" .")
    missing = []
    if not title:
        missing.append("your job title or role")
    if not start_date or not end_date:
        missing.append("the start and end month/year")
    if missing:
        return {"reply": f"Before I add this experience at {original['company']}, please share {' and '.join(missing)}.", "updates": None}
    entry = {"title": title, "company": original["company"], "start_date": start_date, "end_date": end_date, "description": original["description"]}
    return {"reply": f"Added your {title} experience at {original['company']} from {start_date} to {end_date}.", "updates": {"work_experience": [entry]}}


def pending_chat_work_experience_completion(
    message: str, candidate: dict, history: list[dict]
) -> dict | None:
    """Collect a new employment record across chat turns before persistence."""
    user_messages = [m.get("content", "") for m in history if m.get("role") == "user"]
    if not user_messages:
        user_messages = [message]
    source = " ".join(str(item) for item in user_messages)
    if re.search(r"\bproject\b", source, re.I) or not re.search(r"\b(?:job|work(?:ing)?|employment|role|position|employed|started)\b", source, re.I):
        return None
    company = ""
    company_match = re.search(r"\b(?:at|for|with)\s+(?P<company>[A-Z][A-Za-z0-9&.' -]+?)(?=\s+(?:as|from|since|in|on)\b|[,.!?;]|$)", source)
    if company_match:
        company = _normalize_profile_text(company_match.group("company"))
    title = ""
    statement = extract_employment_statement(source)
    if statement:
        title, company = statement["title"], statement["company"] or company
    title_match = re.search(r"\b(?:as|role(?:d)?\s+as|position(?:ed)?\s+as)\s+(?:an?\s+)?(?P<title>[A-Za-z][A-Za-z0-9 /&+'-]+?)(?=\s+(?:at|for|with|from|since)\b|[,.!?;]|$)", source, re.I)
    if not title and title_match:
        title = _normalize_profile_text(title_match.group("title"))
    if not title:
        for answer in user_messages:
            answer = _normalize_profile_text(answer)
            if _is_actual_job_role(answer):
                title = answer.strip(" .")
                break
    start = end = ""
    range_match = _CHAT_EXPERIENCE_RANGE.search(source)
    if range_match:
        start, end = range_match.group("start"), range_match.group("end")
    else:
        start_match = re.search(r"\b(?:from|since|starting(?:\s+in)?|started\s+in)\s+(" + _CHAT_EXPERIENCE_DATE + r")\b", source, re.I)
        if start_match:
            start = start_match.group(1)
        if re.search(r"\b(?:present|currently|ongoing|now|today)\b", source, re.I):
            end = "Present"
        else:
            end_match = re.search(r"\b(?:to|until|through|till|ended\s+in)\s+(" + _CHAT_EXPERIENCE_DATE + r")\b", source, re.I)
            if end_match:
                end = end_match.group(1)
    for answer in user_messages:
        answer = _normalize_profile_text(answer)
        if not re.fullmatch(rf"\s*({_CHAT_EXPERIENCE_DATE})\s*", answer, re.I):
            continue
        if not start and not _is_open_ended_experience_value(answer):
            start = answer
        elif not end:
            end = "Present" if _is_open_ended_experience_value(answer) else answer
    if not (title or company or start or end):
        return None
    entry = {k: v for k, v in {"title": title, "company": company, "start_date": start, "end_date": end}.items() if v}
    missing = _incomplete_new_chat_experience({"work_experience": [entry]}, candidate)
    if missing:
        return {"reply": "Before I add that work experience, please share " + ", ".join(missing[:-1]) + (" and " if len(missing) > 1 else "") + missing[-1] + ".", "updates": None}
    collision = _timeline_collision(candidate.get("work_experience") or [], [entry], "work_experience")
    if collision:
        old_item, new_item = collision
        old_name = f"{old_item.get('title') or 'a role'} at {old_item.get('company') or 'a company'}"
        new_name = f"{new_item.get('title') or 'a role'} at {new_item.get('company') or 'a company'}"
        return {"reply": f"The dates for {new_name} overlap with {old_name}. Were these happening at the same time, or should I correct one of the date ranges? Please confirm before I save this.", "updates": None}
    return {"reply": f"Added your {title} experience at {company} from {start} to {end}.", "updates": {"work_experience": [entry]}}

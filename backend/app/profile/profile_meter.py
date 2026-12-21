"""Deterministic Profile Meter computed from the candidate's saved profile.

The meter answers one question: could a recruiter (or Adam, the matcher) find
and place this candidate without guessing? It reads only the persisted
profile: the profile writer's display and filters, the legacy profile
columns, the candidate_preferences row, saved certifications and uploaded
certificate files. It never calls a model, so:

* the same profile always gives the same score;
* adding information can only keep or raise the score;
* the score goes down only when information is actually removed.

Each dimension is a list of checks worth fixed points. A check passes if
*any* source holds the fact, so a manual edit counts as soon as it is saved,
before the profile writer has absorbed it. Dimension ids match the ids the
chat agent already uses for its "Missing detail" hint.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

STRONG_THRESHOLD = 90
DEVELOPING_THRESHOLD = 60
VISIBLE_TO_ADAM_THRESHOLD = 80

# Order is the order gaps are suggested in when points are equal.
DIMENSION_WEIGHTS: dict[str, int] = {
    "target_direction": 15,
    "recent_impact": 15,
    "skills_depth": 15,
    "location_auth": 12,
    "comp_logistics": 12,
    "domain_scope": 10,
    "education_credentials": 10,
    "story_motivation": 11,
}

DIMENSION_TITLES: dict[str, str] = {
    "target_direction": "Roles you want",
    "recent_impact": "Recent work and results",
    "skills_depth": "Skills",
    "location_auth": "Location and work authorization",
    "comp_logistics": "Pay, job type and start date",
    "domain_scope": "Industry and level",
    "education_credentials": "Education and certifications",
    "story_motivation": "Summary and what you want next",
}

_RESULT_WORDS = re.compile(
    r"\b(?:built|launched|shipped|deployed|delivered|won|award|published|"
    r"users?|customers?|clients?|patients?|revenue|saved|improv\w*|"
    r"increas\w*|reduc\w*|grew|grow\w*|cut|automat\w*|achiev\w*)\b",
    re.IGNORECASE,
)
_HAS_NUMBER = re.compile(r"\d")

# Digits that say *when* or *which version*, never *how much*: years, dates,
# and tool or standard versions ("Python 3", "ISO 27001", "HTML5", "Q3").
# They are removed before the result-number check so "Worked with Python 3
# since 2021" no longer passes as a measured result.
_DATE_DIGITS = re.compile(
    r"\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b"  # 01/02/2023
    r"|\b(?:19|20)\d{2}[/.-]\d{1,2}\b"  # 2023-01
    r"|\b\d{1,2}[/.-](?:19|20)\d{2}\b"  # 01/2023
    r"|'\d{2}\b"  # '21
    # 1998, 2023 - but not money or a count: "$2000", "2000 users", "2000+".
    r"|(?<![$₹€£,.\d])\b(?:19[5-9]\d|20\d{2})\b(?![,.]?\d)"
    r"(?!\s*(?:\+|%|k\b|x\b|users?|customers?|clients?|people|members|"
    r"students|patients|employees|orders|transactions|downloads|installs|"
    r"leads|tickets|requests|records|hours|units|stores|sites|accounts|"
    r"subscribers|followers|visitors|calls|deals|candidates|hires|projects|"
    r"schools|cities|branches|outlets|rupees|dollars|inr|usd))",
    re.IGNORECASE,
)
_VERSIONED_NAME = re.compile(
    r"(?:\b(?:python|java|javascript|angular|angularjs|vue|vuejs|react|reactjs|"
    r"node|nodejs|php|ruby|rails|django|flask|spring|spring boot|swift|kotlin|"
    r"scala|perl|golang|rust|ios|android|windows|ubuntu|centos|rhel|debian|"
    r"macos|office|microsoft|dynamics|excel|html|css|ecmascript|oauth|http|"
    r"ipv|web|bootstrap|laravel|tensorflow|pytorch|gpt|llama|gemini|claude|"
    r"mysql|postgres|postgresql|mongodb|redis|elasticsearch|kafka|spark|"
    r"hadoop|jdk|jre|iso|itil|sap|oracle|sql server|unity|unreal|cobol|"
    r"selenium|junit|jest|webpack|docker|kubernetes|terraform|ansible|jenkins|"
    r"tableau|power bi|sharepoint|salesforce)|\.net|\bc\+\+)[\s-]*v?\d+(?:\.\d+)*\+?",
    re.IGNORECASE,
)
_ALNUM_TOKEN = re.compile(r"[A-Za-z0-9]*\d[A-Za-z0-9]*(?:\.\d+)*")
# A digit with one of these suffixes is a quantity, a rank or a measure:
# 10x, 5k, 2M, 3cr, 12LPA, 1st, 200ms, 4GB.
_QUANTITY_TOKEN = re.compile(
    r"\d+(?:\.\d+)?(?:x|k|m|mn|mm|b|bn|cr|crore|l|lac|lakh|lakhs|lpa|"
    r"st|nd|rd|th|ms|s|sec|secs|min|mins|h|hr|hrs|kb|mb|gb|tb|pb)",
    re.IGNORECASE,
)


def _has_result_number(text: str) -> bool:
    """Whether ``text`` holds a number that measures something.

    Years, dates and version numbers are ignored; any other digit still
    counts (team sizes, percentages, money, users, ranks, grades).
    """
    if not text or not _HAS_NUMBER.search(text):
        return False
    stripped = _VERSIONED_NAME.sub(" ", _DATE_DIGITS.sub(" ", text))

    def _drop_codes(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.isdigit() or _QUANTITY_TOKEN.fullmatch(token):
            return token
        if re.fullmatch(r"\d+(?:\.\d+)+", token):  # 4.5, 2.5 (ratings, money)
            return token
        return " "  # HTML5, S3, EC2, Q3, B2B, v2.1

    return bool(_HAS_NUMBER.search(_ALNUM_TOKEN.sub(_drop_codes, stripped)))


_GENERIC_TEXT = {
    "n a",
    "na",
    "none",
    "not applicable",
    "not available",
    "unknown",
    "tbd",
    "to be decided",
    "any",
    "anything",
    "open to anything",
}
_GENERIC_ROLE_WORDS = {"professional", "employee", "worker"}


def _meaningful_text(value: Any, minimum: int = 1) -> bool:
    text = _text(value)
    return len(text) >= minimum and _key(text) not in _GENERIC_TEXT


def _specific_role(value: Any) -> bool:
    words = _key(value).split()
    return _meaningful_text(value, 4) and not (
        len(words) == 1 and words[0] in _GENERIC_ROLE_WORDS
    )


def _valid_role(value: Any) -> bool:
    return _meaningful_text(value, 2)


def _meaningful_collection(values: Any) -> list[str]:
    """Return unique, non-placeholder values for quality checks."""
    return [
        value
        for value in _names(values, "name", "title", "value")
        if _meaningful_text(value)
    ]


# ---------------------------------------------------------------------------
# Small value helpers
# ---------------------------------------------------------------------------


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return dict(value) if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
        except (TypeError, ValueError):
            return [stripped]
        return parsed if isinstance(parsed, list) else [parsed]
    return list(value) if isinstance(value, list) else []


def _text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return " ".join(value.split())
    return ""


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _text(value).lower()).strip()


def _names(values: Any, *keys: str) -> list[str]:
    """Return the non-empty names in a list of strings or dicts, de-duplicated."""
    seen: set[str] = set()
    output: list[str] = []
    for item in _as_list(values):
        if isinstance(item, dict):
            name = next((_text(item.get(k)) for k in keys if _text(item.get(k))), "")
        else:
            name = _text(item)
        if name and _key(name) not in seen:
            seen.add(_key(name))
            output.append(name)
    return output


def _first_text(*values: Any) -> str:
    return next((_text(v) for v in values if _text(v)), "")


def _any_list(*values: Any) -> list[str]:
    for value in values:
        names = _names(value, "name", "title", "value")
        if names:
            return names
    return []


# ---------------------------------------------------------------------------
# Canonical view
# ---------------------------------------------------------------------------


@dataclass
class _Role:
    title: str
    company: str
    start: str
    description: str
    bullets: list[str] = field(default_factory=list)
    numbered_bullets: int = 0
    industry: str = ""
    skills_used: list[str] = field(default_factory=list)
    kind: str = "job"

    @property
    def body(self) -> str:
        return " ".join([self.description, *self.bullets]).strip()


@dataclass
class MeterView:
    roles: list[_Role]
    projects: list[dict[str, Any]]
    skills: list[str]
    skills_with_evidence: int
    writer_skill_count: int
    education: list[dict[str, Any]]
    certifications: list[str]
    target_roles: list[str]
    target_levels: list[str]
    current_level: str
    industries: list[str]
    base_location: str
    base_country: str
    work_modes: list[str]
    target_locations: list[str]
    target_countries: list[str]
    authorizations: dict[str, str]
    open_to_any_location: bool
    salary: str
    availability: str
    employment_types: list[str]
    summary: str
    highlights: list[str]
    motivation: str
    experience_years: float | None
    is_fresher: bool


def _writer_roles(display: dict[str, Any]) -> list[_Role]:
    roles: list[_Role] = []
    for item in _as_list(display.get("experience")):
        if not isinstance(item, dict):
            continue
        bullets: list[str] = []
        numbered = 0
        for bullet in _as_list(item.get("bullets")):
            text = _text(bullet.get("text") if isinstance(bullet, dict) else bullet)
            if not text:
                continue
            bullets.append(text)
            status = bullet.get("number_status") if isinstance(bullet, dict) else None
            if status in {"stated", "approximate"} or _has_result_number(text):
                numbered += 1
        role = _Role(
            title=_text(item.get("title")),
            company=_text(item.get("company")),
            start=_text(item.get("start")),
            description=_text(item.get("scope")),
            bullets=bullets,
            numbered_bullets=numbered,
            industry=_text(item.get("industry")),
            skills_used=_names(item.get("skills_used")),
            kind=_text(item.get("kind")) or "job",
        )
        if role.title or role.company:
            roles.append(role)
    return roles


def _legacy_roles(candidate: dict[str, Any], parsed: dict[str, Any]) -> list[_Role]:
    records = _as_list(candidate.get("work_experience")) or _as_list(
        parsed.get("work_experience")
    )
    roles: list[_Role] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        description = _first_text(item.get("description"), item.get("summary"))
        role = _Role(
            title=_first_text(item.get("title"), item.get("role")),
            company=_text(item.get("company")),
            start=_first_text(
                item.get("start_date"), item.get("startDate"), item.get("dates")
            ),
            description=description,
            numbered_bullets=1 if _has_result_number(description) else 0,
        )
        if role.title or role.company:
            roles.append(role)
    return roles


def _base_location(
    filters: dict[str, Any], candidate: dict[str, Any], parsed: dict[str, Any]
) -> tuple[str, str]:
    base = _as_dict(filters.get("base_location"))
    country = _text(base.get("country"))
    parts = [_text(base.get(k)) for k in ("city", "region", "country")]
    text = ", ".join(p for p in parts if p)
    if not text:
        text = _first_text(candidate.get("location"), parsed.get("location"))
    return text, country


def _authorizations(filters: dict[str, Any]) -> dict[str, str]:
    output: dict[str, str] = {}
    for item in _as_list(filters.get("work_authorization")):
        if not isinstance(item, dict):
            continue
        country = _key(item.get("country"))
        status = _text(item.get("status"))
        if country and status and status != "unknown":
            output[country] = status
    return output


def _uploaded_certificate_count(candidate: dict[str, Any]) -> int:
    return sum(
        1
        for item in _as_list(candidate.get("candidate_certificates"))
        if isinstance(item, dict) and (item.get("id") or item.get("file_name"))
    )


def certification_names(candidate: dict[str, Any], raw: dict[str, Any]) -> list[str]:
    """Every certification the profile holds, minus ones the candidate removed."""
    writer = _as_dict(raw.get("profile_writer"))
    display = _as_dict(writer.get("display"))
    parsed = _as_dict(candidate.get("parsed_resume_json"))
    from app.profile.service import certification_key

    removed = {
        certification_key(name) for name in _names(raw.get("certifications_removed"))
    }
    names = _names(
        [
            *_as_list(raw.get("certifications")),
            *_as_list(display.get("certifications")),
            *_as_list(parsed.get("certifications")),
        ],
        "name",
        "title",
    )
    return [name for name in names if certification_key(name) not in removed]


def build_view(
    candidate: dict[str, Any],
    raw: dict[str, Any] | None = None,
    prefs_row: dict[str, Any] | None = None,
) -> MeterView:
    raw = raw if isinstance(raw, dict) else _as_dict(candidate.get("raw_data"))
    prefs = prefs_row or {}
    parsed = _as_dict(candidate.get("parsed_resume_json"))
    writer = _as_dict(raw.get("profile_writer"))
    display = _as_dict(writer.get("display"))
    filters = _as_dict(writer.get("filters"))
    narrative_facts = [
        item
        for item in _as_list(raw.get("narrative_facts"))
        if isinstance(item, dict)
        and item.get("verification_status") != "superseded"
        and _text(item.get("value"))
    ]
    narrative_by_category: dict[str, list[str]] = {}
    for item in narrative_facts:
        narrative_by_category.setdefault(_key(item.get("category")), []).append(
            _text(item.get("value"))
        )

    writer_roles = _writer_roles(display)
    roles = writer_roles or _legacy_roles(candidate, parsed)

    writer_skills = [s for s in _as_list(display.get("skills")) if isinstance(s, dict)]
    skills = _names(
        [
            *writer_skills,
            *_as_list(candidate.get("skills")),
            *_as_list(parsed.get("skills")),
        ],
        "name",
        "skill",
    )
    skills_with_evidence = sum(1 for s in writer_skills if _text(s.get("evidence")))

    education = [
        {
            "credential": _text(item.get("credential")),
            "institution": _text(item.get("institution")),
        }
        for item in _as_list(display.get("education"))
        if isinstance(item, dict)
    ] + [
        {
            "credential": _first_text(item.get("degree"), item.get("field")),
            "institution": _first_text(item.get("institution"), item.get("school")),
        }
        for item in _as_list(candidate.get("education"))
        or _as_list(parsed.get("education"))
        if isinstance(item, dict)
    ]
    education = [e for e in education if e["credential"] or e["institution"]]

    certifications = certification_names(candidate, raw)
    certifications += [
        _text(item.get("name"))
        for item in _as_list(filters.get("licences"))
        if isinstance(item, dict)
        and _text(item.get("name"))
        and item.get("status") in {"held", "in_progress"}
    ]
    certifications += ["uploaded certificate"] * _uploaded_certificate_count(candidate)

    base_location, base_country = _base_location(filters, candidate, parsed)

    remote_pref = _first_text(
        prefs.get("remote_preference"),
        raw.get("work_type_preference"),
        raw.get("remote_preference"),
    )
    work_modes = _names(filters.get("work_modes")) or (
        [remote_pref] if remote_pref else []
    )

    salary_filter = _as_dict(filters.get("salary"))
    salary = _first_text(
        salary_filter.get("stated_as"),
        salary_filter.get("min"),
        salary_filter.get("max"),
        prefs.get("expected_salary"),
        raw.get("expected_salary"),
        raw.get("salary_expectation"),
    )
    availability = _first_text(
        filters.get("availability_text"),
        filters.get("available_in_weeks"),
        prefs.get("notice_period"),
        raw.get("availability"),
        raw.get("notice_period"),
    )

    years: float | None
    try:
        raw_years = candidate.get("experience_years")
        if raw_years is None:
            raw_years = parsed.get("experience_years")
        years = float(raw_years) if raw_years not in (None, "") else None
    except (TypeError, ValueError):
        years = None

    job_roles = [r for r in roles if r.kind in {"job", "contract_or_freelance"}]
    current_level = _text(filters.get("current_level"))
    is_fresher = not job_roles and (years is None or years < 1)
    if current_level and current_level != "entry" and job_roles:
        is_fresher = False

    return MeterView(
        roles=roles,
        projects=[p for p in _as_list(raw.get("projects")) if isinstance(p, dict)],
        skills=skills,
        skills_with_evidence=skills_with_evidence,
        writer_skill_count=len(writer_skills),
        education=education,
        certifications=certifications,
        target_roles=_any_list(
            filters.get("target_titles"),
            prefs.get("preferred_roles"),
            raw.get("preferred_roles"),
        ),
        target_levels=_names(filters.get("target_levels")),
        current_level=current_level,
        industries=_any_list(
            filters.get("industries"),
            prefs.get("preferred_industries"),
            raw.get("target_industries"),
        ),
        base_location=base_location,
        base_country=base_country,
        work_modes=work_modes,
        target_locations=_any_list(
            prefs.get("preferred_locations"),
            raw.get("location_preferences"),
            raw.get("preferred_locations"),
        ),
        target_countries=_names(filters.get("target_countries")),
        authorizations=_authorizations(filters),
        open_to_any_location=bool(raw.get("open_to_any_location")),
        salary=salary,
        availability=availability,
        employment_types=_any_list(
            filters.get("employment_types"),
            prefs.get("employment_types"),
            raw.get("employment_types"),
        ),
        summary=_first_text(
            display.get("summary"),
            candidate.get("summary"),
            candidate.get("bio"),
            parsed.get("summary"),
            *narrative_by_category.get("professional_background", []),
            *narrative_by_category.get("career_motivation", []),
        ),
        highlights=_names(display.get("highlights")),
        motivation=_first_text(
            filters.get("search_context"),
            raw.get("career_goals"),
            raw.get("motivation"),
            raw.get("job_search_reason"),
            *narrative_by_category.get("career_motivation", []),
        ),
        experience_years=years,
        is_fresher=is_fresher,
    )


# ---------------------------------------------------------------------------
# Rubric
# ---------------------------------------------------------------------------


@dataclass
class _Check:
    points: float
    passed: bool
    gap: str


def _dimension(checks: list[_Check], weight: int) -> dict[str, Any]:
    total = sum(c.points for c in checks)
    earned = sum(c.points for c in checks if c.passed)
    scale = weight / total if total else 0.0
    gaps = [
        {"gap": c.gap, "points": round(c.points * scale, 1)}
        for c in checks
        if not c.passed
    ]
    return {
        "earned": round(earned * scale, 2),
        "weight": weight,
        "score": round(100 * earned / total) if total else 0,
        "gaps": gaps,
        "gap": gaps[0]["gap"] if gaps else "",
    }


def _target_direction(v: MeterView) -> list[_Check]:
    target_roles = [_role for _role in v.target_roles if _valid_role(_role)]
    specific_roles = [_role for _role in target_roles if _specific_role(_role)]
    return [
        _Check(
            6, bool(target_roles), "the job titles or kinds of role they want next"
        ),
        _Check(
            3,
            bool(specific_roles),
            "a specific target role rather than only a broad job family",
        ),
        _Check(
            3,
            bool(v.target_levels or v.current_level),
            "the level they are aiming for, such as entry, mid or senior",
        ),
        _Check(3, bool(v.industries), "the industries or domains they want to work in"),
    ]


def _recent_impact(v: MeterView) -> list[_Check]:
    if v.is_fresher:
        work = [r for r in v.roles if r.kind == "internship"] or v.roles
        project_text = " ".join(
            _first_text(p.get("description"), p.get("summary"), p.get("details"))
            for p in v.projects
        )
        body = " ".join([*(r.body for r in work), project_text]).strip()
        has_item = bool(work or v.projects)
        return [
            _Check(
                5,
                has_item,
                "their strongest project, internship or coursework and what it was",
            ),
            _Check(
                5,
                len(body) >= 40,
                "what they built or did in that project or internship",
            ),
            _Check(
                5,
                bool(_has_result_number(body) or _RESULT_WORDS.search(body)),
                "what came of that project, such as a result, users, a grade or prize",
            ),
        ]
    recent = v.roles[0] if v.roles else None
    body = recent.body if recent else ""
    detail_count = len(recent.bullets) if recent else 0
    return [
        _Check(4, recent is not None, "their most recent role, with title and company"),
        _Check(
            4,
            len(body) >= 40 and len(set(_key(body).split())) >= 8,
            "what they own in their most recent role",
        ),
        _Check(
            3,
            detail_count >= 2 or len(body) >= 160,
            "two or three things they did in their most recent role",
        ),
        _Check(
            4,
            bool(recent and (recent.numbered_bullets or _has_result_number(body))),
            "one result from their most recent role, with a rough number",
        ),
    ]


def _skills_depth(v: MeterView) -> list[_Check]:
    skills = _meaningful_collection(v.skills)
    count = len(skills)
    evidenced = (
        v.writer_skill_count > 0 and v.skills_with_evidence * 2 >= v.writer_skill_count
    )
    applied = any(r.skills_used for r in v.roles) or (
        count > 0 and any(_key(s) in _key(r.body) for s in skills for r in v.roles)
    )
    return [
        _Check(4, count >= 3, "their main skills and tools"),
        _Check(3, count >= 6, "a few more of the skills and tools they use"),
        _Check(2, count >= 10, "the rest of their skills and tools"),
        _Check(4, evidenced, "how and where they used their key skills"),
        _Check(2, applied, "which skills they used in their recent work"),
    ]


def _location_auth(v: MeterView) -> list[_Check]:
    has_targets = bool(
        v.target_locations or v.target_countries or v.open_to_any_location
    )
    base_key = _key(v.base_country) or _key(v.base_location)
    foreign = [
        _key(c)
        for c in v.target_countries
        if _key(c) and not (base_key and _key(c) in base_key)
    ]
    authorized = all(country in v.authorizations for country in foreign) and bool(
        v.base_location or v.authorizations
    )
    return [
        _Check(
            4,
            _meaningful_text(v.base_location),
            "the city and country they are based in",
        ),
        _Check(
            3, bool(v.work_modes), "whether they want remote, hybrid or on-site work"
        ),
        _Check(2, has_targets, "the cities or countries they want to work in"),
        _Check(
            3,
            authorized,
            "whether they can work in each target country or need sponsorship",
        ),
    ]


def _comp_logistics(v: MeterView) -> list[_Check]:
    return [
        _Check(
            4, _meaningful_text(v.salary, 2), "the pay they are looking for"
        ),
        _Check(
            4,
            _meaningful_text(v.availability, 3),
            "when they can start or their notice period",
        ),
        _Check(
            4,
            bool(v.employment_types),
            "the employment type they want, such as full-time or contract",
        ),
    ]


def _domain_scope(v: MeterView) -> list[_Check]:
    industry = bool(v.industries or any(r.industry for r in v.roles))
    level = bool(
        _meaningful_text(v.current_level, 3)
        or v.experience_years is not None
        or v.is_fresher
    )
    dated = any(r.start for r in v.roles) or (v.is_fresher and bool(v.education))
    return [
        _Check(4, industry, "the industry or domain they work in"),
        _Check(3, level, "their current level and years of experience"),
        _Check(3, dated, "the dates of their roles"),
    ]


def _education_credentials(v: MeterView) -> list[_Check]:
    return [
        _Check(
            5,
            any(_meaningful_text(e["credential"], 3) for e in v.education),
            "their highest degree or qualification",
        ),
        _Check(
            2,
            any(_meaningful_text(e["institution"], 2) for e in v.education),
            "where they studied",
        ),
        _Check(
            3,
            any(_meaningful_text(c, 3) for c in v.certifications),
            "any certifications or licences they hold",
        ),
    ]


def _story_motivation(v: MeterView) -> list[_Check]:
    return [
        _Check(
            4,
            len(v.summary) >= 60 and len(set(_key(v.summary).split())) >= 10,
            "a short summary of their background",
        ),
        _Check(
            3,
            bool(v.highlights) or len(v.summary) >= 200,
            "the achievement they are proudest of",
        ),
        _Check(
            4,
            _meaningful_text(v.motivation, 20)
            and len(set(_key(v.motivation).split())) >= 4,
            "why they are looking now and what they want next",
        ),
    ]


_RUBRIC = {
    "target_direction": _target_direction,
    "recent_impact": _recent_impact,
    "skills_depth": _skills_depth,
    "location_auth": _location_auth,
    "comp_logistics": _comp_logistics,
    "domain_scope": _domain_scope,
    "education_credentials": _education_credentials,
    "story_motivation": _story_motivation,
}


# A switch to an unrelated role (``raw["role_change"]``, set by the chat):
# work so far counts for less until the profile shows the new role. Each cap
# scales with how many of the new role's required skills are demonstrated.
RECENT_WORK_FLOOR = 50
DOMAIN_SWITCH_CAP = 60
DOMAIN_RELEVANCE_NEEDED = 0.5


def unrelated_switch(raw: dict[str, Any], role: str) -> bool:
    """Whether the candidate switched to ``role`` from an unrelated one."""
    change = _as_dict(raw.get("role_change"))
    return change.get("related") is False and _key(change.get("to")) == _key(role)


def _cap(dimension: dict[str, Any], score: int, gap: str) -> None:
    if dimension["score"] <= score:
        return
    lost = dimension["weight"] * (dimension["score"] - score) / 100
    dimension["score"] = score
    dimension["earned"] = round(dimension["weight"] * score / 100, 2)
    dimension["gaps"] = [{"gap": gap, "points": round(lost, 1)}, *dimension["gaps"]]
    dimension["gap"] = gap


def _apply_switch_caps(
    dimensions: dict[str, dict[str, Any]], relevance: float, role: str
) -> None:
    _cap(
        dimensions["recent_impact"],
        round(RECENT_WORK_FLOOR + (100 - RECENT_WORK_FLOOR) * relevance),
        f"work, projects or training that shows they can do {role} work",
    )
    if relevance < DOMAIN_RELEVANCE_NEEDED:
        _cap(
            dimensions["domain_scope"],
            DOMAIN_SWITCH_CAP,
            f"any experience, study or interest in the field of {role}",
        )


_MATCH_FILLER = frozenset(
    "a an and the of in with for to on using skills skill experience knowledge".split()
)


def _competency_words(value: Any) -> frozenset[str]:
    """Meaningful words, singular ("stakeholders" and "stakeholder" match)."""
    return frozenset(
        w[:-1] if len(w) > 3 and w.endswith("s") else w
        for w in _key(value).split()
        if w not in _MATCH_FILLER
    )


def _competency_shown(required: str, demonstrated: list[str]) -> bool:
    """Whether a required competency appears in the demonstrated list.

    The role evaluator writes both lists in free text, so the same skill can
    be spelled differently ("ReactJS" vs "React", or "React" vs "Frontend
    development with React"). Exact matches still count; alias spellings and
    a phrase that contains the other one's words now count too.
    """
    from skill_normalization import canonical_skill_key

    required_key = _key(required)
    required_canonical = canonical_skill_key(required)
    required_words = _competency_words(required)
    for item in demonstrated:
        if _key(item) == required_key or (
            required_canonical and canonical_skill_key(item) == required_canonical
        ):
            return True
        words = _competency_words(item)
        if not words or not required_words:
            continue
        # The shown item names everything the requirement names, or it names
        # more than half of the requirement and nothing outside it.
        if required_words <= words:
            return True
        if words <= required_words and len(words) * 2 > len(required_words):
            return True
    return False


def label_for(percent: int) -> str:
    if percent >= STRONG_THRESHOLD:
        return "Strong"
    if percent >= DEVELOPING_THRESHOLD:
        return "Developing"
    return "Building"


def calculate_profile_meter(
    candidate: dict[str, Any],
    raw_data: dict[str, Any] | None = None,
    prefs_row: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Score the saved profile; the result is the API's profile strength detail."""
    raw = (
        raw_data if isinstance(raw_data, dict) else _as_dict(candidate.get("raw_data"))
    )
    view = build_view(candidate, raw_data, prefs_row)
    role_evaluation = None
    if view.target_roles:
        from app.profile.role_evaluation import (
            evidence_fingerprint,
            resolve_primary_role,
            validate_snapshot,
        )

        role = resolve_primary_role(raw, prefs_row)
        if not role:
            role = view.target_roles[0]
        role_evaluation = validate_snapshot(
            _as_dict(raw.get("eve_ai")).get("role_evaluation")
            or raw.get("role_evaluation"),
            role=role,
            fingerprint=evidence_fingerprint(candidate, role),
        )
    dimensions = {
        dim_id: _dimension(_RUBRIC[dim_id](view), weight)
        for dim_id, weight in DIMENSION_WEIGHTS.items()
    }
    if role_evaluation:
        # Role evaluation is advisory input, never an independent score. It
        # only tightens existing role-dependent checks when validated evidence
        # is available; unsupported roles retain the generic meter behavior.
        demonstrated = [str(item) for item in role_evaluation["demonstrated"]]
        relevant = {
            re.sub(r"[^a-z0-9]+", " ", str(item["name"]).casefold()).strip(): str(
                item["name"]
            )
            for item in role_evaluation["competencies"]
            if item["importance"] == "required"
        }
        if relevant:
            shown = sum(
                1 for name in relevant.values() if _competency_shown(name, demonstrated)
            )
            relevant_coverage = shown / len(relevant)
            dimensions["skills_depth"]["role_relevance"] = round(
                relevant_coverage * 100
            )
            dimensions["skills_depth"]["score"] = min(
                dimensions["skills_depth"]["score"], round(relevant_coverage * 100)
            )
            dimensions["skills_depth"]["earned"] = round(
                dimensions["skills_depth"]["weight"]
                * dimensions["skills_depth"]["score"]
                / 100,
                2,
            )
            if relevant_coverage == 0 and dimensions["skills_depth"]["score"] > 0:
                dimensions["skills_depth"]["gap"] = (
                    "evidence of skills relevant to the selected target role"
                )
            if unrelated_switch(raw, role_evaluation["role"]):
                _apply_switch_caps(
                    dimensions, relevant_coverage, role_evaluation["role"]
                )
    percent = int(round(sum(d["earned"] for d in dimensions.values())))
    percent = max(0, min(100, percent))

    # A complete-looking resume is not the same as a complete search profile.
    # Keep 100% reserved for explicitly confirmed search and impact details;
    # otherwise one LLM pass or a stale preference must not jump the meter to
    # complete.
    recent_role = view.roles[0] if view.roles else None
    recent_body = recent_role.body if recent_role else ""
    if not view.employment_types:
        percent = min(percent, 95)
    if not recent_role or not (
        recent_role.numbered_bullets or _has_result_number(recent_body)
    ):
        percent = min(percent, 95)
    writer = _as_dict(raw.get("profile_writer"))
    if _as_list(writer.get("to_confirm")):
        percent = min(percent, 95)
    label = label_for(percent)

    gaps = sorted(
        (
            {"topic_id": dim_id, "title": DIMENSION_TITLES[dim_id], **gap}
            for dim_id, dim in dimensions.items()
            for gap in dim["gaps"]
        ),
        key=lambda item: -item["points"],
    )
    roles_open = bool(view.target_roles) and bool(
        view.base_location
        or view.target_locations
        or view.target_countries
        or view.open_to_any_location
    )
    # New jobs never closes again once it has been open (app.jobs.unlock).
    roles_open = roles_open or bool(raw.get("jobs_unlocked_at"))
    return {
        "profile_strength": {"percent": percent, "label": label},
        "percent": percent,
        "label": label,
        "scoring": "profile_rubric_v1",
        "role_evaluation": role_evaluation,
        "is_fresher": view.is_fresher,
        "dimensions": {
            dim_id: {
                "title": DIMENSION_TITLES[dim_id],
                "score": dim["score"],
                "weight": dim["weight"],
                "earned_points": dim["earned"],
                "gap": dim["gap"],
            }
            for dim_id, dim in dimensions.items()
        },
        "roles_open": roles_open,
        "visible_to_adam": percent >= VISIBLE_TO_ADAM_THRESHOLD,
        "ninety_percent_guidance": {
            "current_percent": percent,
            "remaining_percent_to_90": max(0, STRONG_THRESHOLD - percent),
            "items": [
                {
                    "question": item["gap"],
                    "topic_id": item["topic_id"],
                    "title": item["title"],
                    "points": item["points"],
                }
                for item in gaps
            ],
        },
    }


def ranked_missing_details(
    meter: dict[str, Any] | None, order: tuple[str, ...] = ()
) -> list[str]:
    """Every missing detail, most valuable first, for the chat agent's hint.

    The highest-value gap wins; ``order`` breaks ties (the chat setup's
    priority order), so Eve asks first about what lifts the profile most.
    """
    items = ((meter or {}).get("ninety_percent_guidance") or {}).get("items") or []
    rank = {dim: index for index, dim in enumerate(order)}
    ranked = sorted(
        items,
        key=lambda item: (
            -float(item.get("points") or 0),
            rank.get(item.get("topic_id"), len(rank)),
        ),
    )
    return [
        str(item.get("question")) for item in ranked if str(item.get("question") or "")
    ]


def missing_detail(meter: dict[str, Any] | None, order: tuple[str, ...] = ()) -> str:
    """The single most valuable missing detail, for the chat agent's hint."""
    ranked = ranked_missing_details(meter, order)
    return ranked[0] if ranked else ""

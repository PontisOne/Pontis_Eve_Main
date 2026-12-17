"""Conservative normalization for public ATS job-board payloads."""

import html
import re
from datetime import UTC, date, datetime, time
from typing import Any
from urllib.parse import urlsplit


def _valid_http_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    parsed = urlsplit(url)
    return url if parsed.scheme.lower() in {"http", "https"} and parsed.netloc else None


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


UNKNOWN_EXPERIENCE_LEVEL = "Not specified"


def normalize_opportunity_type(value: Any, default: str = "jobs") -> str:
    """Return the database/API opportunity_type contract: ``jobs`` or ``intern``."""
    normalized = str(value or "").strip().casefold().replace("-", " ").replace("_", " ")
    if normalized in {
        "intern",
        "internship",
        "intern ship",
        "internship role",
        "intern co op",
        "co op",
        "student placement",
        "graduate internship",
    }:
        return "intern"
    if normalized in {
        "job",
        "jobs",
        "full time",
        "fulltime",
        "permanent",
        "regular",
        "employment",
        "work",
    }:
        return "jobs"
    return default if default in {"jobs", "intern"} else ""


def classify_opportunity_type(job: dict[str, Any], description: Any = None) -> str:
    """Classify an opportunity conservatively; descriptions alone are weak evidence.

    A normal job mentioning an intern or internal work must remain a job.  A
    provider's structured employment type or an explicit internship title is
    authoritative; prose is used only for explicit internship signals.
    """
    structured = (
        job.get("structured_data")
        if isinstance(job.get("structured_data"), dict)
        else {}
    )
    raw = (
        structured.get("raw_source", {}).get("payload", {})
        if isinstance(structured.get("raw_source"), dict)
        else {}
    )
    values = [
        job.get("employment_type"),
        job.get("employmentType"),
        job.get("employment_status"),
        job.get("job_type"),
        job.get("type"),
        raw.get("employmentType"),
        raw.get("employment_type"),
        raw.get("jobType"),
        raw.get("job_type"),
        job.get("opportunity_type"),
        job.get("position_type"),
        raw.get("opportunity_type"),
        raw.get("position_type"),
    ]
    explicit = " ".join(str(v) for v in values if v not in (None, "")).casefold()
    if re.search(
        r"\b(intern(ship)?|co[- ]?op|student placement|graduate internship)\b", explicit
    ):
        return "intern"
    title = str(job.get("title") or "")
    if re.search(r"\b(intern(ship)?|co[- ]?op|student placement)\b", title, re.I):
        return "intern"
    text = _html_text(description)
    # Description prose is authoritative only when it describes the candidate's
    # role, not when it mentions prior experience or a program being managed.
    if re.search(
        r"\b(?:join|work|serve|be employed|hired)\b[^.\n]{0,100}\b(?:as an intern|internship role|intern position|co[- ]?op|student placement)\b"
        r"|\b(?:as an intern|internship role|intern position|co[- ]?op|student placement)\b[^.\n]{0,100}\b(?:join|work|serve|be employed|hired)\b",
        text,
        re.I,
    ):
        return "intern"
    return "jobs"


def _json_safe(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    return value


def _skill_list(value: Any) -> list[str]:
    """Return JSON-safe skill strings without treating arbitrary objects as skills."""
    if isinstance(value, str):
        value = re.split(r"[,;/|]", value)
    if not isinstance(value, (list, tuple, set)):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


_KNOWN_JOB_SKILLS = (
    "AWS CDK",
    "CloudFormation",
    "GitHub Actions",
    "Spring Boot",
    "PostgreSQL",
    "MongoDB",
    "Postgres",
    "Kubernetes",
    "Terraform",
    "Prometheus",
    "Grafana",
    "Docker",
    "Python",
    "Java",
    "JavaScript",
    "TypeScript",
    "Golang",
    "Go",
    "Linux",
    "Jenkins",
    "REST",
    "REST APIs",
    "gRPC",
    "GraphQL",
    "Redis",
    "MySQL",
    "SQL",
    "Git",
    "Azure",
    "GCP",
    "AWS",
    "Kafka",
    "FastAPI",
    "Django",
    "Flask",
    "React",
    "Node.js",
    "Ruby",
    "C#",
    ".NET",
    "PHP",
    "Shell scripting",
    "Salesforce",
    "Workday",
    "Excel",
    "Infrastructure as Code",
    "CI/CD",
)
_SKILL_ALIASES = {"postgres": "PostgreSQL", "postgresql": "PostgreSQL"}

_SKILL_METADATA_PATTERNS = (
    re.compile(r"^(?:full[- ]?time|part[- ]?time|contract|intern(?:ship)?|permanent)$", re.I),
    re.compile(r"^(?:remote|hybrid|on[- ]?site|onsite|work from home)$", re.I),
    re.compile(r"^(?:job description|responsibilities|requirements|qualifications|benefits?|about the company)$", re.I),
    re.compile(r"^(?:bachelor'?s?|master'?s?|b\.?tech|m\.?tech|mba|graduation|certifications?)$", re.I),
    re.compile(r"^\d+\s*(?:\+|[-–—]\s*\d+)?\s*(?:years?|yrs?)$", re.I),
    re.compile(r"^(?:senior|junior|mid[- ]level|entry[- ]level|lead|principal)$", re.I),
    re.compile(r"^(?:ctc|lpa|salary|compensation)\b.*", re.I),
    re.compile(r"^(?:https?://|www\.)", re.I),
)
_GENERIC_SKILL_KEYS = {
    "communication skills", "team player", "hardworking", "self motivated",
    "self-motivated", "soft skills", "technical skills", "professional skills",
}


def validate_skill_values(values: Any, *, excluded: Any = None) -> list[str]:
    """Normalize skill-like values while rejecting obvious metadata.

    This intentionally has no allowlist: new technologies and professional
    capabilities remain valid unless they clearly match metadata patterns.
    """
    excluded_keys = {
        re.sub(r"\s+", " ", str(value).strip()).casefold()
        for value in _skill_list(excluded)
        if isinstance(value, str) and value.strip()
    }
    result: list[str] = []
    seen: set[str] = set()
    for value in _skill_list(values):
        clean = re.sub(r"\s+", " ", value).strip(" .;:-")
        if not clean or len(clean) > 80 or len(clean.split()) > 8:
            continue
        folded = clean.casefold()
        if folded in excluded_keys or folded in _GENERIC_SKILL_KEYS:
            continue
        if any(pattern.fullmatch(clean) for pattern in _SKILL_METADATA_PATTERNS):
            continue
        if re.search(r"\b(?:years?|yrs?)\b", clean, re.I) and re.search(r"\d", clean):
            continue
        if re.search(r"(?:₹|\$|€|£|\b(?:usd|inr|lpa|ctc)\b)", clean, re.I):
            continue
        key = _SKILL_ALIASES.get(folded, clean).casefold()
        if key not in seen:
            seen.add(key)
            result.append(_SKILL_ALIASES.get(folded, clean))
    return result


def _normalize_skill_values(values: Any) -> list[str]:
    """Return concise, case-insensitively deduplicated professional skills."""
    result: list[str] = []
    seen: set[str] = set()
    for value in _skill_list(values):
        clean = re.sub(r"\s+", " ", value).strip(" .;:-")
        if not clean or len(clean.split()) > 5 or len(clean) > 60:
            continue
        clean = _SKILL_ALIASES.get(clean.casefold(), clean)
        key = clean.casefold()
        if key not in seen:
            seen.add(key)
            result.append(clean)
    return result


_THEIRSTACK_TECHNOLOGY_SLUG_NAMES = {
    "amazon-web-services": "AWS",
    "aws": "AWS",
    "azure": "Azure",
    "c-plus-plus": "C++",
    "c-sharp": "C#",
    "ci-cd": "CI/CD",
    "dotnet": ".NET",
    "gcp": "GCP",
    "go": "Go",
    "golang": "Golang",
    "google-cloud-platform": "Google Cloud Platform",
    "graphql": "GraphQL",
    "kubernetes": "Kubernetes",
    "mongodb": "MongoDB",
    "mysql": "MySQL",
    "next-js": "Next.js",
    "node-js": "Node.js",
    "nodejs": "Node.js",
    "postgres": "PostgreSQL",
    "postgresql": "PostgreSQL",
    "react-js": "React",
    "reactjs": "React",
    "rest-api": "REST API",
    "ruby-on-rails": "Ruby on Rails",
    "sql-server": "SQL Server",
    "typescript": "TypeScript",
    "vue-js": "Vue.js",
}
_THEIRSTACK_SLUG_ACRONYMS = {
    "api",
    "aws",
    "css",
    "gcp",
    "html",
    "http",
    "sql",
    "ui",
    "ux",
}


def _theirstack_technology_skills(values: Any) -> list[str]:
    """Turn trusted TheirStack technology slugs into display-safe skill names."""
    readable: list[str] = []
    for value in _skill_list(values):
        slug = value.strip().casefold().replace("_", "-")
        if not re.fullmatch(r"[a-z0-9][a-z0-9+.#-]*", slug):
            continue
        name = _THEIRSTACK_TECHNOLOGY_SLUG_NAMES.get(slug)
        if not name:
            name = " ".join(
                part.upper() if part in _THEIRSTACK_SLUG_ACRONYMS else part.capitalize()
                for part in slug.split("-")
            )
        readable.append(name)
    return _normalize_skill_values(readable)


def _extract_jd_skills(description: Any) -> list[str]:
    """Extract known technical skills from labelled sections and JD prose."""
    text = _html_text(description)
    found: list[str] = []
    for skill in sorted(_KNOWN_JOB_SKILLS, key=len, reverse=True):
        if skill == "Go" and not _mentions_go_language(text):
            continue
        # The newly added business tools use ordinary whole-word boundaries so
        # punctuation such as ``Excel.`` is accepted while variants such as
        # ``excelled`` are rejected.  Keep the established stricter pattern
        # for the pre-existing vocabulary (notably C#/.NET handling).
        pattern = (
            r"\bGo\b"
            if skill == "Go"
            else (
                rf"(?<!\w){re.escape(skill)}(?!\w)"
                if skill in {"Salesforce", "Workday", "Excel"}
                else rf"(?<![\w+#.]){re.escape(skill)}(?![\w+#.])"
            )
        )
        if re.search(pattern, text, re.I):
            found.append(skill)
    return _normalize_skill_values(found)


def _extract_explicit_jd_skills(description: Any) -> list[str]:
    """Extract known skills only from explicitly mandatory JD sections."""
    text = _html_text(description)
    section = re.search(
        r"(?:required\s+skills?|required\s+qualifications?|technical\s+skills?|"
        r"must[- ]have|mandatory\s+skills?|qualifications\s+required)\s*:?"
        r"(?P<body>.*?)(?=\n\s*(?:preferred|nice\s+to\s+have|responsibilities|benefits|about\b)|\Z)",
        text,
        re.I | re.S,
    )
    return _extract_jd_skills(section.group("body")) if section else []


_GO_LANGUAGE_CONTEXT = re.compile(
    r"(?:"
    r"\bgo\s*/\s*golang\b|"
    r"\bgo\s+(?:programming|language|development|developer|services|applications)\b|"
    r"\b(?:written|write|writing)\s+(?:in\s+)?go\b|"
    r"\b(?:experience|proficiency)\s+(?:with|in)\s+go\b|"
    r"\bgo\s*(?:,|and|or)\s*(?:golang|python|java|javascript|typescript|ruby|c#|php)\b|"
    r"\b(?:golang|python|java|javascript|typescript|ruby|c#|php)\s*(?:,|and|or)\s*go\b"
    r")",
    re.I,
)


def _mentions_go_language(text: str) -> bool:
    """Return whether ``Go`` is used as the programming language, not a verb."""
    return bool(_GO_LANGUAGE_CONTEXT.search(text))


def _ats_id(value: Any) -> str:
    """Do not turn a missing provider ID into the literal string ``'None'``."""
    return str(value).strip() if value is not None else ""


def _first(*values: Any) -> Any:
    return next((v for v in values if v not in (None, "", [], {})), None)


def parse_ats_datetime(value: Any) -> datetime | None:
    """Return an UTC-aware datetime from public ATS date representations.

    PostgreSQL's asyncpg driver validates Python bind values before applying
    SQL casts.  Keep dates as datetime objects here rather than serializing
    them to ISO strings, so the value is safe to bind to ``timestamptz``.
    """
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=UTC)
    if isinstance(value, (int, float)) and value > 946684800000:
        try:
            return datetime.fromtimestamp(value / 1000, tz=UTC)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            # ``fromisoformat`` accepts offsets and fractional seconds.  Python
            # versions before 3.11 do not consistently accept a trailing Z.
            parsed = datetime.fromisoformat(
                f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
            )
        except (TypeError, ValueError, OverflowError):
            return None
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    return None


# Kept as a local compatibility alias for callers that imported the former
# helper.  New code should use the explicit, shared parser above.
_date = parse_ats_datetime


def _html_text(value: Any) -> str:
    text = html.unescape(str(value or ""))
    text = re.sub(r"</?(?:p|li|ul|ol|h[1-6]|br)\b[^>]*>", "\n", text, flags=re.I)
    return re.sub(r"<[^>]+>", "", text)


def _location_parts(value: Any) -> dict[str, Any]:
    """Extract reliable location components while retaining the raw value."""
    raw = value
    if isinstance(value, dict):
        raw = _first(
            value.get("name"),
            value.get("location"),
            value.get("city"),
            value.get("raw"),
        )
        city, state, country = (
            value.get("city"),
            value.get("state"),
            value.get("country"),
        )
    else:
        city = state = country = None
    text = str(raw).strip() if raw not in (None, "") else None
    parts = [p.strip() for p in text.split(",")] if text else []
    if text and not city and len(parts) >= 2:
        city = parts[0]
    if text and not state and len(parts) >= 3:
        state = parts[-2]
    if text and not country and len(parts) >= 2:
        country = parts[-1]
    return {
        "location": text,
        "city": city,
        "state": state,
        "country": country,
        "raw": raw,
    }


def _section_fields(description: Any) -> tuple[str | None, str | None]:
    text = _html_text(description).strip()
    labels = r"Requirements|Required Qualifications|Qualifications|Skills|Required Skills|What You Bring|Must Have|Responsibilities|What You'll Do|Duties|Key Responsibilities|Your Responsibilities"
    matches = list(re.finditer(rf"(?im)^\s*(?P<label>{labels})\s*:?[ \t]*$", text))
    values = {"requirements": [], "responsibilities": []}
    req = {
        "requirements",
        "required qualifications",
        "qualifications",
        "skills",
        "required skills",
        "what you bring",
        "must have",
    }
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[match.end() : end].strip(" \n:-")
        key = (
            "requirements"
            if match.group("label").casefold() in req
            else "responsibilities"
        )
        if body:
            values[key].append(body)
    return (
        "\n\n".join(values["requirements"]) or None,
        "\n\n".join(values["responsibilities"]) or None,
    )


def _experience_evidence(description: Any) -> list[dict[str, Any]]:
    text = _html_text(description)
    pattern = re.compile(
        r"(?<!\w)(?P<value>(?:(?:minimum|at\s+least)\s+)?\d+(?:\.\d+)?\s*(?:\+|[-\u2013\u2014]\s*\d+(?:\.\d+)?|to\s+\d+(?:\.\d+)?)?\s*(?:years?|yrs?)\b)",
        re.I,
    )
    result = []
    for match in pattern.finditer(text):
        value = re.sub(r"\s+", " ", match.group("value")).strip()
        nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", value)]
        result.append(
            {
                "text": value,
                "minimum_years": nums[0] if nums else None,
                "maximum_years": nums[1] if len(nums) > 1 else None,
                "section": text[
                    max(0, text.rfind("\n", 0, match.start()) + 1) : match.start()
                ].strip()
                or None,
                "source": text[max(0, match.start() - 80) : match.end() + 80],
            }
        )
    return result


def _jd_evidence(description: Any) -> dict[str, Any]:
    """Extract only values stated under an explicit label in the JD."""
    text, found = _html_text(description), {}
    patterns = {
        "employment_type": r"(?im)^\s*(?:employment|job)\s*type\s*[:\-]\s*(full[ -]?time|part[ -]?time|contract|temporary|internship)\b",
        "remote_policy": r"(?im)^\s*(?:workplace|work location|remote policy)\s*[:\-]\s*(remote|hybrid|on[ -]?site)\b",
        "experience_level": r"(?im)^\s*(?:experience level|seniority|senior level)\s*[:\-]\s*([^\n]{2,80})",
        "experience_required": r"(?im)^\s*(?:experience required|required experience)\s*[:\-]\s*([^\n]{2,100})",
        "salary_range": r"(?im)^\s*(?:salary range|salary|compensation)\s*[:\-]\s*([^\n]{3,100})",
        "skills_required": r"(?im)^\s*(?:required skills|technical skills|skills required)\s*[:\-]\s*([^\n]{2,300})",
    }
    for key, pattern in patterns.items():
        if match := re.search(pattern, text):
            value = match.group(1).strip(" .;")
            found[key] = (
                [v.strip() for v in re.split(r"[,;/|]", value) if v.strip()]
                if key == "skills_required"
                else value
            )
    return found


_UNDISCLOSED_SALARY_VALUES = {
    "not disclosed",
    "not provided",
    "not specified",
    "none",
    "n/a",
    "na",
}
_UNDISCLOSED_EXPERIENCE_VALUES = {
    "not disclosed",
    "not provided",
    "not specified",
    "none",
    "n/a",
    "na",
    "no experience required",
    "experience not required",
}


def _is_explicitly_undisclosed(value: Any, field: str) -> bool:
    """Recognize only an explicit provider value or labelled-JD statement.

    A missing source value is intentionally not evidence of non-disclosure: it
    can mean the provider omitted it or the deterministic parser missed it.
    """
    if not isinstance(value, str):
        return False
    normalized = " ".join(value.casefold().split()).strip(" .;:")
    allowed = (
        _UNDISCLOSED_SALARY_VALUES
        if field == "salary_range"
        else _UNDISCLOSED_EXPERIENCE_VALUES
    )
    return normalized in allowed


def _explicitly_undisclosed_metadata(
    job: dict[str, Any], evidence: dict[str, Any], source: str
) -> dict[str, bool]:
    """Return source-proven non-disclosure flags for the deterministic ATSs."""
    flags: dict[str, bool] = {}
    for field, provider_keys in {
        "salary_range": ("salary_range", "salaryRange", "salary"),
        "experience_required": ("experience_required", "experienceRequired"),
    }.items():
        values = [evidence.get(field), *(job.get(key) for key in provider_keys)]
        if source == "ashby" and field == "salary_range":
            compensation = job.get("compensation")
            if isinstance(compensation, dict):
                values.append(compensation.get("summary"))
        if any(_is_explicitly_undisclosed(value, field) for value in values):
            flags[field] = True
    return flags


def _experience_from_text(description: Any) -> str | None:
    """Return the strongest candidate-experience requirement in a JD.

    All matches are scored: explicit ``of experience`` language wins, while
    company-history phrases (``for over N years``, ``founded N years ago``)
    are rejected.  Ties prefer the general requirement over a specialized
    ``including ...`` clause, making the result independent of prose order.
    """
    text = _html_text(description)
    written_numbers = {
        "zero": "0",
        "one": "1",
        "two": "2",
        "three": "3",
        "four": "4",
        "five": "5",
        "six": "6",
        "seven": "7",
        "eight": "8",
        "nine": "9",
        "ten": "10",
    }
    written_number = r"(?:" + "|".join(written_numbers) + r")"
    pattern = re.compile(
        r"(?<!\w)(?P<value>(?:(?:minimum(?:\s+of)?|at\s+least|over|mindestens)\s+)?"
        rf"(?:\d+(?:\.\d+)?|(?<!\w){written_number}(?!\w))\s*(?:\+|[-\u2013\u2014]\s*(?:\d+(?:\.\d+)?|(?<!\w){written_number}(?!\w))|to\s+(?:\d+(?:\.\d+)?|(?<!\w){written_number}(?!\w)))?\s*"
        r"(?:years?|yrs?|jahre)\b)(?P<qualifier>\s+(?:of\s+(?:relevant\s+)?(?:hands[- ]on\s+)?experience|(?:relevante\s+)?erfahrung))?",
        re.I,
    )
    candidates = []
    for match in pattern.finditer(text):
        value = re.sub(r"\s+", " ", match.group("value")).strip()
        context = text[max(0, match.start() - 45) : match.end() + 65]
        before = text[max(0, match.start() - 35) : match.start()]
        if re.search(r"(?:for\s+over)\s*$|(?:founded|established)\s*$", before, re.I):
            continue
        if re.search(
            r"(?:in business|serving clients|serving generations|providing services|years ago|years of (?:company\s+)?history|jahre der unternehmensgeschichte)",
            context,
            re.I,
        ):
            continue
        after = text[match.end() : match.end() + 90]
        score = 0
        if re.match(
            r"\s+(?:of\s+(?:relevant\s+)?(?:hands[- ]on\s+)?experience|(?:relevante\s+)?erfahrung)\b",
            after,
            re.I,
        ):
            score += 100
        if re.search(
            r"\b(?:candidate|applicant|ideal candidate|looking for|you|kandidat(?:en|in)?)\b",
            before,
            re.I,
        ):
            score += 20
        if re.search(r"\bincluding\b", before, re.I):
            score -= 15
        # Store one stable numeric representation, never the surrounding
        # qualification paragraph.  Ranges use a simple hyphen and minimum
        # requirements use a plus sign.
        numbers = re.findall(
            rf"\d+(?:\.\d+)?|(?<!\w){written_number}(?!\w)", value, re.I
        )
        numbers = [written_numbers.get(number.casefold(), number) for number in numbers]
        if len(numbers) > 1:
            normalized = f"{numbers[0]}-{numbers[1]} years"
        elif numbers:
            minimum_suffix = (
                "+"
                if re.match(r"(?:minimum|at\s+least|over|mindestens)\b", value, re.I)
                or "+" in value
                else ""
            )
            normalized = f"{numbers[0]}{minimum_suffix} years"
        else:
            continue
        candidates.append((score, match.start(), normalized))
    if not candidates:
        return None
    return max(candidates, key=lambda item: (item[0], -item[1]))[2]


def _lever_required_skills(job: dict[str, Any], description: Any) -> list[str]:
    """Extract explicit skills from Lever's required-qualification lists."""
    skills: list[str] = []
    for section in job.get("lists") or []:
        if not isinstance(section, dict):
            continue
        heading = _html_text(section.get("text"))
        if not re.search(r"required|qualification|must have|skill", heading, re.I):
            continue
        content = str(section.get("content") or "")
        for item in re.findall(r"<li\b[^>]*>(.*?)</li>", content, re.I | re.S):
            value = re.sub(r"\s+", " ", _html_text(item)).strip(" .;:-")
            if value and not re.search(
                r"\b\d+\s*\+?\s*(?:years?|yrs?)\b|degree|bachelor|master|location",
                value,
                re.I,
            ):
                skills.append(value)
    if not skills:
        skills = _skill_list(_jd_evidence(description).get("skills_required"))
    return list(dict.fromkeys(skills))


def _metadata(
    job: dict[str, Any], source: str, *, description: Any, **explicit: Any
) -> dict[str, Any]:
    evidence = _jd_evidence(description)
    metadata_keys = (
        "employment_type",
        "remote_policy",
        "experience_level",
        "experience_required",
        "salary_range",
        "skills_required",
        "skills",
        "created_at",
    )
    result = {
        key: _first(explicit.get(key), evidence.get(key)) for key in metadata_keys
    }
    result["opportunity_type"] = classify_opportunity_type(
        {**job, **explicit}, description
    )
    # Preserve an explicit years requirement even when a provider omits its
    # dedicated field. This applies uniformly to all normalized sources.
    result["experience_required"] = _first(
        _experience_from_text(description), result["experience_required"]
    )
    undisclosed = (
        _explicitly_undisclosed_metadata(job, evidence, source)
        if source in {"greenhouse", "lever", "ashby"}
        else {}
    )
    # Keep the canonical fields reserved for actual requirements.  The marker
    # records the explicit source statement without turning "Not disclosed"
    # into a candidate-facing salary or experience value.
    for field in undisclosed:
        if _is_explicitly_undisclosed(result.get(field), field):
            result[field] = None
    # A concrete requirement in the same posting wins over an otherwise
    # explicit non-disclosure string from a secondary source field.
    undisclosed = {
        field: value
        for field, value in undisclosed.items()
        if not _text(result.get(field))
    }
    # ``skills_required`` is a required JSON column. Keep provider-supplied
    # and explicitly labelled requirements there. Broad technologies merely
    # mentioned in prose are general job skills, not mandatory requirements.
    # They remain available through ``skills`` for search and ranking.
    required_sources = [*_skill_list(result["skills_required"])]
    if source not in {"fantastic", "theirstack"}:
        required_sources.extend(_skill_list(evidence.get("skills_required")))
        required_sources.extend(_extract_explicit_jd_skills(description))
    explicit_required = _normalize_skill_values(required_sources)
    general_skills = _normalize_skill_values(
        [
            *_skill_list(result.get("skills")),
            *explicit_required,
            *_extract_jd_skills(description),
        ]
    )
    result["skills_required"] = explicit_required
    result["skills"] = general_skills
    # This column is NOT NULL.  A stated requirement (for example, "5+ years")
    # is useful evidence but is deliberately not converted into a guessed
    # seniority bucket.  When neither source states experience, retain an
    # explicit unknown representation rather than SQL NULL.
    result["experience_level"] = (
        _text(result["experience_level"])
        or _text(result["experience_required"])
        or UNKNOWN_EXPERIENCE_LEVEL
    )
    categories = (
        job.get("categories") if isinstance(job.get("categories"), dict) else {}
    )
    source_data = {
        k: v
        for k, v in {
            "requisition_id": _first(
                job.get("requisition_id"),
                job.get("requisitionId"),
                job.get("requisition"),
            ),
            "workplace_type": _first(
                job.get("workplaceType"), job.get("workplace_type")
            ),
            "all_locations": categories.get("allLocations"),
            "departments": job.get("departments"),
            "offices": job.get("offices"),
            "team": job.get("team"),
            "compensation": job.get("compensation"),
            "metadata": job.get("metadata"),
            "custom_fields": job.get("customFields"),
            "location_details": job.get("location")
            if isinstance(job.get("location"), dict)
            else None,
            "workable_code": _first(job.get("shortcode"), job.get("code")),
        }.items()
        if v not in (None, "", [], {})
    }
    result["structured_data"] = {
        "source": source,
        "raw_source": {
            "provider": source,
            "schema_version": 1,
            "payload": _json_safe(job),
        },
        "experience_requirements": _experience_evidence(description),
        **source_data,
    }
    if undisclosed:
        result["structured_data"]["explicitly_undisclosed"] = undisclosed
    result["requirements"], result["responsibilities"] = _section_fields(description)
    return result


def extract_lever_job_url(job: dict[str, Any]) -> str | None:
    urls = job.get("urls") if isinstance(job.get("urls"), dict) else {}
    return next(
        (
            url
            for value in (urls.get("show"), job.get("hostedUrl"), urls.get("apply"))
            if (url := _valid_http_url(value))
        ),
        None,
    )


def extract_ashby_job_url(job: dict[str, Any]) -> str | None:
    return next(
        (
            url
            for value in (job.get("jobUrl"), job.get("applyUrl"))
            if (url := _valid_http_url(value))
        ),
        None,
    )


def _lever_description(job: dict[str, Any]) -> str | None:
    parts = [
        _text(job.get(key))
        for key in ("descriptionPlain", "description", "descriptionHtml")
    ]
    for section in job.get("lists") or []:
        if isinstance(section, dict):
            parts.extend(
                filter(
                    None,
                    [
                        _text(section.get("text")),
                        _text(_html_text(section.get("content"))),
                    ],
                )
            )
    unique = list(dict.fromkeys(part for part in parts if part))
    return "\n".join(unique) or None


def _ashby_description(job: dict[str, Any]) -> str | None:
    """Retain Ashby's plain-text description alongside HTML variants."""
    parts = [
        _text(job.get(key))
        for key in ("descriptionPlain", "description", "descriptionHtml")
    ]
    unique = list(dict.fromkeys(part for part in parts if part))
    return "\n".join(unique) or None


def normalize_greenhouse(job: dict[str, Any], company_name: str) -> dict[str, Any]:
    description = job.get("content")
    # Greenhouse's public board response supplies ``updated_at`` but no
    # original posted/created timestamp.  It must not be treated as a posting
    # date: leaving this as None lets persistence retain an existing source
    # timestamp or use its established NOW() fallback for a new row.
    meta = _metadata(
        job,
        "greenhouse",
        description=description,
        experience_level=_first(job.get("experience_level"), job.get("seniority")),
        experience_required=job.get("experience_required"),
        remote_policy=_first(job.get("remote_policy"), job.get("workplace_type")),
        skills_required=_first(job.get("skills_required"), job.get("skills")),
        created_at=None,
    )
    departments = job.get("departments") or []
    loc = _location_parts(job.get("location"))
    meta["locations"] = [loc] if loc.get("location") else []
    return {
        "ats_job_id": _ats_id(job.get("id")),
        "company_name": company_name,
        "title": job.get("title"),
        "description": description,
        "department": ", ".join(
            d.get("name") for d in departments if isinstance(d, dict) and d.get("name")
        )
        or None,
        **loc,
        "remote": bool(job.get("remote"))
        if isinstance(job.get("remote"), bool)
        else None,
        "employment_type": meta.get("employment_type"),
        "salary_range": meta.get("salary_range"),
        "job_url": job.get("absolute_url"),
        "ats_type": "greenhouse",
        **meta,
    }


def normalize_lever(job: dict[str, Any], company_name: str) -> dict[str, Any]:
    description = _lever_description(job)
    categories = (
        job.get("categories") if isinstance(job.get("categories"), dict) else {}
    )
    experience = _first(
        job.get("experience_required"),
        _jd_evidence(description).get("experience_required"),
        _experience_from_text(description),
    )
    skills = _first(
        job.get("skills"),
        job.get("skillsRequired"),
        _lever_required_skills(job, description),
    )
    meta = _metadata(
        job,
        "lever",
        description=description,
        employment_type=categories.get("commitment"),
        experience_level=_first(
            job.get("experience_level"),
            job.get("seniority"),
            categories.get("seniority"),
        ),
        experience_required=experience,
        remote_policy=_first(job.get("workplaceType"), categories.get("workplace")),
        created_at=parse_ats_datetime(
            _first(job.get("createdAt"), job.get("created_at"))
        ),
        skills_required=skills,
    )
    loc = _location_parts(categories.get("location"))
    meta["locations"] = (
        [_location_parts(v) for v in categories.get("allLocations", [])]
        if isinstance(categories.get("allLocations"), list)
        else ([loc] if loc.get("location") else [])
    )
    return {
        "ats_job_id": _ats_id(job.get("id")),
        "company_name": company_name,
        "title": job.get("text"),
        "description": description,
        **loc,
        "remote": _first(
            job.get("isRemote"),
            str(meta.get("remote_policy", "")).casefold() == "remote",
        ),
        "department": categories.get("team"),
        "salary_range": meta.get("salary_range"),
        "job_url": extract_lever_job_url(job),
        "ats_type": "lever",
        **meta,
    }


def normalize_ashby(job: dict[str, Any], company_name: str) -> dict[str, Any]:
    description = _ashby_description(job)
    compensation = (
        job.get("compensation") if isinstance(job.get("compensation"), dict) else {}
    )
    salary_candidates = [
        job.get("salaryRange"),
        job.get("salary_range"),
        compensation.get("summary"),
    ]
    if (
        compensation.get("minValue") is not None
        and compensation.get("maxValue") is not None
    ):
        salary_candidates.append(
            f"{compensation.get('currency') or ''} {compensation['minValue']} - {compensation['maxValue']} {compensation.get('interval') or ''}".strip()
        )
    # A concrete value from any trusted Ashby salary source wins over a
    # conflicting explicit non-disclosure value from another source.
    salary = next(
        (
            value
            for value in salary_candidates
            if _text(value) and not _is_explicitly_undisclosed(value, "salary_range")
        ),
        _first(*salary_candidates),
    )
    # ``publishedAt`` is Ashby's public posting timestamp.  Do not substitute
    # other lifecycle timestamps when it is absent or malformed.
    meta = _metadata(
        job,
        "ashby",
        description=description,
        employment_type=_first(job.get("employmentType"), job.get("employment_type")),
        experience_level=_first(
            job.get("experienceLevel"),
            job.get("experience_level"),
            job.get("seniority"),
        ),
        experience_required=job.get("experienceRequired"),
        remote_policy=_first(
            job.get("workplaceType"), "Remote" if job.get("isRemote") is True else None
        ),
        salary_range=salary,
        created_at=parse_ats_datetime(job.get("publishedAt")),
        skills_required=_first(job.get("skills"), job.get("skillsRequired")),
    )
    department = (
        job.get("department") if isinstance(job.get("department"), dict) else {}
    )
    team = job.get("team") if isinstance(job.get("team"), dict) else {}
    raw_locations = job.get("locations") or job.get("location")
    loc_values = raw_locations if isinstance(raw_locations, list) else [raw_locations]
    loc = _location_parts(loc_values[0] if loc_values else None)
    meta["locations"] = [
        _location_parts(v) for v in loc_values if v not in (None, "", {})
    ]
    meta["salary"] = compensation
    return {
        "ats_job_id": _ats_id(job.get("id")),
        "company_name": company_name,
        "title": job.get("title"),
        "description": description,
        **loc,
        "remote": job.get("isRemote")
        if isinstance(job.get("isRemote"), bool)
        else None,
        "department": _first(
            department.get("name"),
            _text(job.get("department")),
            team.get("name"),
            _text(job.get("team")),
        ),
        "salary_range": meta.get("salary_range"),
        "job_url": extract_ashby_job_url(job),
        "ats_type": "ashby",
        **meta,
    }


def normalize_workable(job: dict[str, Any], company_name: str) -> dict[str, Any]:
    description = job.get("description")
    location = job.get("location")
    meta = _metadata(
        job,
        "workable",
        description=description,
        employment_type=job.get("employment_type"),
        experience_level=_first(job.get("experience_level"), job.get("seniority")),
        experience_required=job.get("experience_required"),
        remote_policy=_first(
            job.get("remote_policy"),
            job.get("workplace_type"),
            "Remote"
            if isinstance(location, dict) and location.get("telecommuting")
            else None,
        ),
        salary_range=_first(job.get("salary_range"), job.get("salary")),
        created_at=parse_ats_datetime(
            _first(
                job.get("published_on"), job.get("published_at"), job.get("created_at")
            )
        ),
        skills_required=_first(job.get("skills"), job.get("skills_required")),
    )
    return {
        "ats_job_id": _ats_id(job.get("id")),
        "company_name": company_name,
        "title": job.get("title"),
        "description": description,
        "department": job.get("department"),
        "location": location.get("city") if isinstance(location, dict) else location,
        "salary_range": meta.get("salary_range"),
        "job_url": job.get("url"),
        "ats_type": "workable",
        **meta,
    }


def normalize_fantastic(job: dict[str, Any]) -> dict[str, Any]:
    """Normalize a global Fantastic record without inventing a registry company."""
    locations = _first(job.get("locations_derived"), job.get("locations_alt"))
    if isinstance(locations, (list, tuple)):
        locations = ", ".join(str(item) for item in locations if item)
    skills = validate_skill_values([
        *_skill_list(job.get("ai_key_skills")),
        *_skill_list(job.get("ai_keywords")),
    ], excluded=(
        [job.get("title"), job.get("organization"), job.get("organization_name"),
         job.get("location"), job.get("countries")]
        + list(job.get("locations_derived") or [])
        + list(job.get("locations_alt") or [])
        + list(job.get("countries_derived") or [])
    ))
    explicit_required = validate_skill_values(
        [
            *_skill_list(job.get("ai_required_skills")),
            *_skill_list(job.get("required_skills")),
            *_skill_list(job.get("skills_required")),
        ],
        excluded=(job.get("title"), job.get("organization"), job.get("organization_name")),
    )
    salary = _first(
        job.get("salary_range"), job.get("salary"), job.get("ai_salary_range")
    )
    description = _first(job.get("description_text"), job.get("description"))
    extraction_text = (
        "\n".join(
            dict.fromkeys(
                filter(
                    None,
                    (
                        description,
                        job.get("ai_requirements_summary"),
                        job.get("requirements"),
                    ),
                )
            )
        )
        or None
    )
    meta = _metadata(
        job,
        "fantastic",
        description=extraction_text,
        employment_type=_first(
            job.get("employment_type"), job.get("ai_employment_type")
        ),
        experience_level=job.get("ai_experience_level"),
        experience_required=_experience_from_text(extraction_text),
        remote_policy=job.get("ai_work_arrangement"),
        salary_range=salary,
        skills=skills,
        skills_required=explicit_required,
        # Fantastic preserves the source job's original publication time in
        # ``date_posted``.  ``date_created`` is the Fantastic record's own
        # creation time and must not replace the source posting timestamp.
        created_at=parse_ats_datetime(job.get("date_posted")),
    )
    useful = (
        "source",
        "source_type",
        "source_domain",
        "source_slug",
        "domain_derived",
        "date_posted",
        "date_created",
        "date_valid_through",
        "ai_employment_type",
        "ai_experience_level",
        "ai_requirements_summary",
        "ai_core_responsibilities",
        "ai_work_arrangement",
        "ai_key_skills",
        "ai_keywords",
        "ai_taxonomies",
        "ai_education",
    )
    meta["structured_data"].update(
        {key: job[key] for key in useful if job.get(key) not in (None, "", [], {})}
    )
    meta["structured_data"]["fantastic"] = {
        key: value
        for key, value in job.items()
        if key not in {"description_text", "description"}
    }
    meta["valid_through"] = parse_ats_datetime(job.get("date_valid_through"))
    if not meta.get("responsibilities") and _text(job.get("ai_core_responsibilities")):
        meta["responsibilities"] = _text(job.get("ai_core_responsibilities"))
    meta["locations"] = (
        [
            _location_parts(v)
            for v in (job.get("locations_derived") or job.get("locations_alt") or [])
        ]
        if isinstance((job.get("locations_derived") or job.get("locations_alt")), list)
        else []
    )
    loc = _location_parts(locations)
    countries = job.get("countries_derived") or job.get("countries")
    if isinstance(countries, (list, tuple)):
        countries = next((value for value in countries if _text(value)), None)
    if _text(countries):
        loc["country"] = _text(countries)
    from location_matching import country_code

    normalized_country_code = country_code(loc.get("country"))
    if normalized_country_code == "IN":
        loc["country"] = "India"
    return {
        "ats_job_id": _ats_id(job.get("id")),
        "ats_type": "fantastic",
        "company_name": _text(job.get("organization"))
        or _text(job.get("organization_name"))
        or "Unknown organization",
        "title": _text(job.get("title")),
        "description": description,
        "department": _text(job.get("department")),
        **loc,
        "country_code": normalized_country_code,
        "job_url": _valid_http_url(job.get("url")),
        "salary_range": meta["salary_range"],
        **meta,
    }


def normalize_theirstack(job: dict[str, Any]) -> dict[str, Any]:
    company_object = (
        job.get("company_object") if isinstance(job.get("company_object"), dict) else {}
    )
    company = job.get("company") if isinstance(job.get("company"), dict) else {}
    company_name = (
        _text(
            _first(
                job.get("company"),
                job.get("company_name"),
                company_object.get("name"),
                company.get("name"),
                job.get("employer"),
                job.get("organization"),
            )
        )
        or "Unknown company"
    )
    location = _first(
        job.get("location"), job.get("job_location"), job.get("locations")
    )
    if isinstance(location, list):
        location = location[0] if location else None
    description = _first(
        job.get("description"), job.get("description_text"), job.get("job_description")
    )
    salary = _first(job.get("salary_range"), job.get("salary"), job.get("compensation"))
    skills = validate_skill_values(
        [
            *_skill_list(job.get("skills")),
            *_skill_list(job.get("technologies")),
            *_theirstack_technology_skills(job.get("technology_slugs")),
        ],
        excluded=(
            job.get("title"), job.get("job_title"), job.get("company_name"),
            company_name, location,
        ),
    )
    explicit_required = validate_skill_values(
        [
            *_skill_list(job.get("skills_required")),
            *_skill_list(job.get("required_skills")),
            *_skill_list(job.get("must_have_skills")),
            *_skill_list(job.get("required_technologies")),
        ],
        excluded=(job.get("title"), job.get("job_title"), job.get("company_name"), company_name, location),
    )
    # TheirStack keyword slugs can be broad job-search terms; retain them in
    # the raw payload below, but do not treat them as required skills.
    meta = _metadata(
        job,
        "theirstack",
        description=description,
        employment_type=_first(
            job.get("employment_status"), job.get("employment_type")
        ),
        experience_level=_first(job.get("job_seniority"), job.get("experience_level")),
        experience_required=_first(
            job.get("experience_required"), _experience_from_text(description)
        ),
        remote_policy=_first(job.get("remote_policy"), job.get("workplace_type")),
        salary_range=salary,
        skills=skills,
        skills_required=explicit_required,
        created_at=parse_ats_datetime(
            _first(job.get("posted_at"), job.get("discovered_at"))
        ),
    )
    meta["structured_data"]["theirstack"] = _json_safe(job)
    meta["structured_data"]["source"] = _first(
        job.get("source"), job.get("source_domain"), job.get("job_board")
    )
    meta["structured_data"]["source_domain"] = _first(
        job.get("source_domain"), job.get("domain")
    )
    for key in ("company", "company_domain", "company_object"):
        if job.get(key) not in (None, "", [], {}):
            meta["structured_data"][key] = _json_safe(job[key])
    for key in ("name", "country", "country_code", "linkedin_url"):
        if company_object.get(key) not in (None, "", [], {}):
            meta["structured_data"].setdefault("company_object", {})[key] = _json_safe(
                company_object[key]
            )
    loc = _location_parts(location)
    if not loc.get("country"):
        loc["country"] = _first(
            job.get("job_country_code"), job.get("country_code"), job.get("job_country")
        )
    return {
        "ats_job_id": _ats_id(_first(job.get("id"), job.get("job_id"))),
        "ats_type": "theirstack",
        "company_name": company_name,
        "title": _first(job.get("job_title"), job.get("title")),
        "description": description,
        **loc,
        "job_url": _valid_http_url(
            _first(job.get("final_url"), job.get("url"), job.get("job_url"))
        ),
        "salary_range": salary,
        **meta,
    }

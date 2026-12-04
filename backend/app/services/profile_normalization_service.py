"""Shared, side-effect-free normalization for candidate profile data."""

import json
import re
from itertools import pairwise
from typing import Any

from app.job_ingestion.normalize import normalize_opportunity_type as _canonical_opportunity_type


_IMMEDIATE_JOINER_PATTERN = re.compile(
    r"\b(?:immediate\s+joiner|i(?:'m| am)?\s+an?\s+immediate\s+joiner)\b",
    re.IGNORECASE,
)


def clean_text(value: Any) -> str:
    """Normalize arbitrary text values for profile data boundaries."""
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


_CERTIFICATION_BOILERPLATE_WORDS = {
    "cert", "certificate", "certificates", "certification", "certifications",
    "certified", "course", "courses", "credential", "credentials", "training",
}
_CONVERSATIONAL_FILLER_WORDS = frozenset({
    "any", "some", "yes", "no", "yeah", "yep", "nope", "sure", "okay", "ok",
    "both", "all", "none", "few", "many", "several", "various",
})
_EMPLOYMENT_TYPE_ALIASES = {
    "full time": "Full-time", "full-time": "Full-time",
    "part time": "Part-time", "part-time": "Part-time",
    "contract work": "Contract", "contractwork": "Contract",
    "contract": "Contract", "freelance work": "Freelance", "freelance": "Freelance",
}


def _normalize_profile_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _normalize_availability_value(value: Any) -> str:
    """Normalize known availability phrases while preserving notice periods."""
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.split()).strip()
    if not cleaned:
        return ""
    return "Immediately" if _IMMEDIATE_JOINER_PATTERN.search(cleaned) else cleaned


def _normalize_salary_expectation(value: Any) -> str:
    """Return a compact, canonical display value without changing its meaning."""
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.split()).strip(" .;:")
    if not cleaned:
        return ""
    # Some legacy payloads contain a replacement character where a range
    # hyphen was decoded incorrectly. Recover the unambiguous numeric range.
    cleaned = re.sub(r"(?<=\d)[�](?=\d)", "-", cleaned)
    # Indian salary answers commonly omit the currency and use a hyphen.
    if re.search(r"\b(?:lpa|lac|lakhs?|per annum|pa)\b", cleaned, re.I):
        # Preserve the established representation for a single amount; use
        # the richer display normalization for an explicit range.
        is_range = bool(re.search(r"\d\s*(?:[-–—]|to)\s*\d", cleaned))
        if is_range:
            cleaned = re.sub(r"\s*[-\u2010-\u2015]\s*", "-", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def _normalize_opportunity_type(value: Any) -> str | None:
    """Return the canonical database/API opportunity type or ``None``."""
    normalized = str(value or "").strip()
    if not normalized:
        return None
    result = _canonical_opportunity_type(value, default="")
    return result if result else None


def _classify_role_and_employment_preferences(
    preferred_roles: Any, employment_types: Any = None, target: dict | None = None
) -> dict:
    """Separate employment labels from genuine preferred-role values."""
    result = dict(target or {})

    def values(value: Any) -> list[str]:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return []
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]

    def canonical(value: str) -> str | None:
        key = re.sub(r"[\u2010-\u2015\-]+", "-", " ".join(value.casefold().split())).strip(" .,;:")
        direct = _EMPLOYMENT_TYPE_ALIASES.get(key)
        if direct:
            return direct
        if re.search(r"\bfull\s*[- ]?time\b", key): return "Full-time"
        if re.search(r"\bpart\s*[- ]?time\b", key): return "Part-time"
        if re.search(r"\bcontract(?:\s+work)?\b", key): return "Contract"
        if re.search(r"\bfreelance(?:\s+work)?\b", key): return "Freelance"
        return None

    def is_relocation_statement(value: str) -> bool:
        if re.search(r"\b(?:not|unwilling)\s+to\s+relocat|\bnot\s+open\s+to\s+relocation", value, re.I):
            return False
        return bool(re.search(r"\b(?:ready|willing|open|able|prepared|can)\s+to\s+(?:relocate|move)\b|\b(?:open|willing|ready)\s+to\s+relocation\b|\bflexible\b[^.!?\n]*\brelocat(?:e|ion|ing)\b|\brelocat(?:e|ion|ing)\b[^.!?\n]*(?:\byes\b|\bi\s+am\b|\bready\b|\bopen\b|\bwilling\b)", value, re.I))

    roles: list[str] = []
    types: list[str] = []
    seen_roles: set[str] = set()
    seen_types: set[str] = set()
    for item in values(preferred_roles):
        if is_relocation_statement(item):
            result["willing_to_relocate"] = True
            continue
        employment = canonical(item)
        if employment:
            if employment not in seen_types:
                types.append(employment); seen_types.add(employment)
            continue
        key = item.casefold()
        if key not in seen_roles:
            roles.append(item); seen_roles.add(key)
    for item in values(employment_types):
        if is_relocation_statement(item):
            result["willing_to_relocate"] = True
            continue
        employment = canonical(item)
        if employment and employment not in seen_types:
            types.append(employment); seen_types.add(employment)
    if preferred_roles is not None or roles:
        result["preferred_roles"] = roles
    if employment_types is not None or types:
        result["employment_types"] = types
    return result


def _normalize_preferred_roles(roles: Any) -> list[str]:
    """Normalize role preferences for stable, idempotent persistence."""
    if not isinstance(roles, list):
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for role in roles:
        if not isinstance(role, str):
            continue
        cleaned = role.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(cleaned)
    return _classify_role_and_employment_preferences(normalized).get("preferred_roles", [])



def _normalize_profile_key(value: Any) -> str:
    return _normalize_profile_text(value).lower()


def _certification_relaxed_key(value: Any) -> str:
    text = re.sub(r"[^\w\s]+", " ", _normalize_profile_key(value))
    tokens = [token for token in text.split() if token not in _CERTIFICATION_BOILERPLATE_WORDS]
    return " ".join(tokens) or text


def _looks_like_certification(value: Any) -> bool:
    return bool(re.search(
        r"\b(?:cert|certificate|certificates|certification|certifications|certified|course|courses|credential|credentials|training|license|licence)\b",
        _normalize_profile_key(value),
    ))


def _normalize_certifications(certifications: Any) -> list[str]:
    if not isinstance(certifications, list):
        return []
    normalized: list[str] = []
    seen_strict: set[str] = set()
    seen_relaxed: set[str] = set()
    for cert in certifications:
        cleaned = _normalize_profile_text(cert)
        if not cleaned:
            continue
        black_belt = re.search(
            r"black belt in ([A-Za-z][A-Za-z ]+?)(?:\s+after|$)",
            cleaned,
            re.IGNORECASE,
        )
        if black_belt:
            cleaned = f"{black_belt.group(1).strip().title()} Black Belt"
            strict_key = _normalize_profile_key(cleaned)
            relaxed_key = _certification_relaxed_key(cleaned)
            if strict_key not in seen_strict and relaxed_key not in seen_relaxed:
                seen_strict.add(strict_key)
                seen_relaxed.add(relaxed_key)
                normalized.append(cleaned)
            continue
        cleaned = re.sub(
            r"^(?:yes\s*[,;:]?\s*)?(?:i\s+(?:have|ahve|hold|possess|earned|obtained|completed|did|am|was)\s+|(?:my|the)\s+(?:credential|qualification|certification)\s+(?:is|was)\s+)",
            "", cleaned, flags=re.IGNORECASE,
        ).strip()
        cleaned = re.sub(r"\s+(?:in|under|within)\s+it\b", "", cleaned, flags=re.IGNORECASE).strip()
        clauses = re.split(r"\s+(?:and|or)\s+(?=(?:i|you|they|we)\s+(?:have|hold|am|are|was|were)\b)", cleaned, flags=re.IGNORECASE)
        cleaned = next((clause.strip() for clause in reversed(clauses) if re.search(r"\b(?:certificate|certification|credential|licen[cs]e|diploma|degree|badge|award|belt|level|dan|grade|rank)\b", clause, re.IGNORECASE)), cleaned)
        rank_in_field = re.fullmatch(r"(?P<rank>.+?)\s+in\s+(?P<field>[A-Za-z][A-Za-z0-9 &'/-]{1,80})", cleaned, flags=re.IGNORECASE)
        if rank_in_field and re.search(r"\b(?:belt|level|dan|grade|rank)\b", rank_in_field.group("rank"), re.I):
            cleaned = f"{rank_in_field.group('field').strip()} {rank_in_field.group('rank').strip()}"
        cleaned = re.sub(r"^(?:yes\s*[,;:]?\s*)?(?:i\s+(?:have|ahve|hold|possess|earned|obtained)\s+|(?:done|did|completed)\s+)", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = re.sub(r"^(?:i\s+)?(?:am|was)\s+(?:a|an|the)\s+", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = re.sub(r"\s+holder\s*$", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = re.sub(r"\barch\b", "architect", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"^(?:my\s+)?certification\s+(?:is|:|-\s*)\s*", "", cleaned, flags=re.IGNORECASE).strip()
        suffix_source = cleaned
        cleaned = re.sub(r"\s+(?:certification|certificate|credential)\s*$", "", cleaned, flags=re.IGNORECASE).strip(" .,:;-\t")
        if cleaned.casefold() in {"aws", "java", "python", "azure", "oracle"} and re.search(r"\b(?:certification|certificate|credential)\b", suffix_source, re.IGNORECASE):
            cleaned = suffix_source
        if not cleaned or cleaned.lower() in _CONVERSATIONAL_FILLER_WORDS or cleaned.lower() in {"none", "n/a", "na", "not applicable"}:
            continue
        strict_key = _normalize_profile_key(cleaned)
        relaxed_key = _certification_relaxed_key(cleaned)
        if strict_key in seen_strict or relaxed_key in seen_relaxed:
            continue
        if len(cleaned) > 140 or len(cleaned.split()) > 16 or (re.search(r"\b(?:i|i've|i have|my|been|am|was|learning|strengthening|studying|skills?)\b", cleaned, re.I) and not re.search(r"\bblack\s+belt\b", cleaned, re.I)):
            continue
        if re.search(r"\b(?:earned|after years|instructor|professional\s+(?:python|aws)|black belt instructor)\b", cleaned, re.I):
            if re.search(r"black belt in ([A-Za-z][A-Za-z ]+)", cleaned, re.I):
                match = re.search(r"black belt in ([A-Za-z][A-Za-z ]+?)(?:\s+after|$)", cleaned, re.I)
                cleaned = f"{match.group(1).strip().title()} Black Belt" if match else ""
            else:
                continue
        if cleaned.casefold() in {"aws", "java", "python", "azure", "oracle", "google cloud"}:
            continue
        if cleaned.casefold() != "professional" and not (_looks_like_certification(cleaned) or re.search(r"\b(?:pmp|cissp|scrum master|aws|azure|google cloud|oracle|salesforce|comptia|full stack|workflow automation engineer|black belt)\b", cleaned, re.I)):
            continue
        seen_strict.add(strict_key)
        seen_relaxed.add(relaxed_key)
        normalized.append(cleaned)
    return normalized


def _parse_raw_data(raw_data: Any) -> dict:
    if isinstance(raw_data, dict):
        return dict(raw_data)
    if isinstance(raw_data, str):
        try:
            parsed = json.loads(raw_data)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _candidate_certification_sources(candidate: dict, extra: Any = None) -> list[str]:
    sources: list[Any] = []
    raw_data = _parse_raw_data(candidate.get("raw_data"))
    if isinstance(raw_data, dict):
        sources.extend(raw_data.get("certifications") or [])
    parsed_resume = _parse_raw_data(candidate.get("parsed_resume_json"))
    if isinstance(parsed_resume, dict):
        sources.extend(parsed_resume.get("certifications") or [])
    if isinstance(extra, list):
        sources.extend(extra)
    elif extra is not None:
        sources.append(extra)
    return _normalize_certifications(sources)


_CONCATENATED_SKILL_ALIASES = (
    ("Google Cloud Platform", "Google Cloud Platform"), ("Object-Oriented Programming", "Object-Oriented Programming"),
    ("Frontend Development", "Frontend Development"), ("Backend Development", "Backend Development"),
    ("Full Stack Development", "Full Stack Development"), ("AI Applications", "AI Applications"),
    ("Database Design", "Database Design"), ("Problem Solving", "Problem Solving"),
    ("Machine Learning", "Machine Learning"), ("Deep Learning", "Deep Learning"), ("Data Analysis", "Data Analysis"),
    ("Data Science", "Data Science"), ("Project Management", "Project Management"), ("Product Management", "Product Management"),
    ("Software Development", "Software Development"), ("React Native", "React Native"), ("React.js", "React.js"),
    ("React JS", "React.js"), ("Node.js", "Node.js"), ("Node JS", "Node.js"), ("TypeScript", "TypeScript"),
    ("JavaScript", "JavaScript"), ("PostgreSQL", "PostgreSQL"), ("MongoDB", "MongoDB"), ("Kubernetes", "Kubernetes"),
    ("FastAPI", "FastAPI"), ("Spring Boot", "Spring Boot"), ("REST APIs", "REST APIs"), ("GraphQL", "GraphQL"),
    ("Next.js", "Next.js"), ("HTML5", "HTML5"), ("Express.js", "Express.js"), ("ExpressJS", "Express.js"),
    ("Flask", "Flask"), ("CSS3", "CSS3"), ("Docker", "Docker"), ("Hibernate", "Hibernate"), ("Qdrant", "Qdrant"),
    ("Angular", "Angular"), ("Vue.js", "Vue.js"), ("Python", "Python"), ("Java", "Java"), ("SQL", "SQL"),
    ("C++", "C++"), ("C#", "C#"), ("AWS", "AWS"), ("Azure", "Azure"), ("Redis", "Redis"), ("MySQL", "MySQL"),
    ("PHP", "PHP"), ("AGI", "AGI"), ("CRM", "CRM"), ("Embeddings", "Embeddings"), ("Semantic Search", "Semantic Search"),
)
_SKILL_ALIASES = {alias.casefold(): canonical for alias, canonical in _CONCATENATED_SKILL_ALIASES}
_SKILL_PATTERN = re.compile("|".join(re.escape(a) for a, _ in sorted(_CONCATENATED_SKILL_ALIASES, key=lambda x: len(x[0]), reverse=True)), re.I)
_TECHNICAL_START = re.compile(r"(?<![A-Za-z0-9+#.])(?:[A-Z]{2,}\d*|[A-Z][A-Za-z]*[a-z][A-Z][A-Za-z0-9+#.]*)\b")
_SKILL_PROSE_PATTERN = re.compile(r"\b(?:i|i'm|im|my|looking|seek(?:ing)?|want|prefer|interested|role|roles|worked|built|developed|implemented|learn(?:ing|ed)?|strengthen(?:ing|ed)?|experience|responsible|responsibilities|contribute|projects|grow|real-world)\b", re.I)
_NON_SKILL_FRAGMENTS = {"network", "attack", "sprint", "backend databases", "java frameworks", "javaops"}


def _split_skill_value(value: Any) -> list[str]:
    if isinstance(value, dict):
        value = value.get("name")
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [part for item in value for part in _split_skill_value(item)]
    text = _normalize_profile_text(value)
    if not text:
        return []
    if text.casefold() in _SKILL_ALIASES:
        return [_SKILL_ALIASES[text.casefold()]]
    pieces = [p.strip() for p in re.split(r"[,;|\n\r\u2022]+", text) if p.strip()]
    if len(pieces) != 1:
        return [part for piece in pieces for part in _split_skill_value(piece)]
    matches = list(_SKILL_PATTERN.finditer(text))
    if len(matches) >= 2 and not _SKILL_PATTERN.sub("", text).strip():
        return [_SKILL_ALIASES[m.group(0).casefold()] for m in matches]
    starts = list(_TECHNICAL_START.finditer(text))
    if len(starts) < 2:
        return [text]
    parts = [text[m.start():n.start()].strip() for m, n in pairwise(starts)] + [text[starts[-1].start():].strip()]
    recovered: list[str] = []
    trailing_phrase = re.compile(
        r"((?:[A-Z]{2,}\d*|[A-Z][A-Za-z]*[a-z][A-Z][A-Za-z0-9+#.]*))\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)"
    )
    for part in parts:
        match = trailing_phrase.fullmatch(part)
        if match:
            recovered.extend([match.group(1), match.group(2)])
        elif part:
            recovered.append(part)
    return recovered


def _normalize_skills(skills: Any, certifications: Any = None) -> list[str]:
    if not isinstance(skills, (list, tuple, set, str, dict)):
        return []
    normalized_certs = _normalize_certifications(certifications or [])
    normalized: list[str] = []
    seen: set[str] = set()
    for item in _split_skill_value(skills):
        cleaned = _SKILL_ALIASES.get(_normalize_profile_text(item).casefold(), _normalize_profile_text(item))
        known_alias = cleaned.casefold() in _SKILL_ALIASES
        if not cleaned or len(cleaned) > 80 or (not known_alias and _SKILL_PROSE_PATTERN.search(cleaned)) or cleaned.casefold() in _NON_SKILL_FRAGMENTS or len(cleaned.split()) > 5 or (not known_alias and re.search(r"[.!?]|\b(?:and|with|for)\b.*\b(?:and|with|for)\b", cleaned, re.I)):
            continue
        key = _normalize_profile_key(cleaned)
        if key in seen:
            continue
        if any(_normalize_profile_key(cleaned) == _normalize_profile_key(cert) or (_certification_relaxed_key(cleaned) == _certification_relaxed_key(cert) and len(_certification_relaxed_key(cert).split()) >= 2) for cert in normalized_certs if _looks_like_certification(cleaned) or _looks_like_certification(cert)):
            continue
        seen.add(key)
        normalized.append(cleaned)
    return normalized


_TIMELINE_ONLY_VALUE = re.compile(r"^\s*(?:\d{4}|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{4})\s*(?:[-–—]|to|through|until)\s*(?:\d{4}|present|current|now|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{4})\s*$", re.I)


def _is_timeline_only_value(value: Any) -> bool:
    text_value = _normalize_profile_text(value)
    return bool(text_value and _TIMELINE_ONLY_VALUE.fullmatch(text_value))
_ROLE_WORDS = frozenset({"architect", "analyst", "associate", "consultant", "coordinator", "designer", "developer", "director", "engineer", "executive", "founder", "head", "intern", "lead", "manager", "officer", "partner", "president", "producer", "professor", "researcher", "scientist", "specialist", "supervisor", "technician", "trainee", "vice president", "vp"})
_TECHNOLOGY_ONLY_VALUES = frozenset({"postgres", "postgresql", "mysql", "mongodb", "redis", "sqlite", "oracle", "sql", "python", "java", "javascript", "typescript", "fastapi", "django", "flask", "react", "angular", "node", "node.js", "spring", "spring boot", "docker", "kubernetes", "aws", "azure", "gcp", "git", "linux", "html", "css"})

def _is_actual_location(value: Any) -> bool:
    text_value = _normalize_profile_text(value)
    if not text_value or _is_timeline_only_value(text_value):
        return False
    return text_value.casefold() not in _TECHNOLOGY_ONLY_VALUES | {"my resume", "resume"}


def _is_actual_job_role(value: Any) -> bool:
    text = _normalize_profile_text(value)
    return bool(text and not _TIMELINE_ONLY_VALUE.fullmatch(text) and text.casefold() not in _TECHNOLOGY_ONLY_VALUES and set(re.findall(r"[a-z]+", text.casefold())) & _ROLE_WORDS)


def _sanitize_profile_field_mapping(values: dict) -> dict:
    if not isinstance(values, dict):
        return {}
    result = dict(values)
    role = result.get("current_role")
    if role is not None and not _is_actual_job_role(role):
        role_text = _normalize_profile_text(role)
        if role_text and role_text.casefold() in _TECHNOLOGY_ONLY_VALUES:
            result["skills"] = _normalize_skills([result.get("skills") or [], role_text])
        result.pop("current_role", None)
    location = result.get("location")
    if location is not None and (not _normalize_profile_text(location) or _TIMELINE_ONLY_VALUE.fullmatch(_normalize_profile_text(location)) or _normalize_profile_text(location).casefold() in _TECHNOLOGY_ONLY_VALUES):
        result.pop("location", None)
    return result


def _normalize_projects(items: Any) -> list[dict]:
    """Normalize explicitly supplied project records into profile shape."""
    if not isinstance(items, list):
        return []
    normalized: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            title = _normalize_profile_text(item)
            record = {"title": title, "description": "", "technologies": []} if title else {}
        elif isinstance(item, dict):
            title = _normalize_profile_text(item.get("title") or item.get("name") or item.get("project_name"))
            role = _normalize_profile_text(item.get("role"))
            description = _normalize_profile_text(item.get("description") or item.get("summary"))
            responsibilities = item.get("responsibilities")
            if isinstance(responsibilities, str):
                responsibilities = [responsibilities]
            responsibilities = [_normalize_profile_text(v) for v in responsibilities or [] if _normalize_profile_text(v)]
            outcomes = item.get("outcomes") or item.get("outcome") or []
            if isinstance(outcomes, str):
                outcomes = [outcomes]
            outcomes = [_normalize_profile_text(v) for v in outcomes if _normalize_profile_text(v)]
            technologies = item.get("technologies") or item.get("skills") or []
            if isinstance(technologies, str):
                technologies = [technologies]
            technologies = [_normalize_profile_text(v) for v in technologies if _normalize_profile_text(v)] if isinstance(technologies, list) else []
            record = {"title": title} if title else {}
            if role: record["role"] = role
            if description: record["description"] = description
            if responsibilities: record["responsibilities"] = list(dict.fromkeys(responsibilities))
            if outcomes: record["outcomes"] = list(dict.fromkeys(outcomes))
            if technologies: record["technologies"] = list(dict.fromkeys(technologies))
        else:
            continue
        title = record.get("title", "")
        if not title:
            continue
        key = _normalize_profile_key(title)
        if key in seen:
            existing = next(p for p in normalized if _normalize_profile_key(p.get("title")) == key)
            for field in ("role", "description"):
                if not existing.get(field) and record.get(field):
                    existing[field] = record[field]
            for field in ("technologies", "responsibilities", "outcomes"):
                if record.get(field):
                    existing[field] = list(dict.fromkeys([*(existing.get(field) or []), *record[field]]))
            continue
        seen.add(key)
        normalized.append(record)
    return normalized


__all__ = ["_EMPLOYMENT_TYPE_ALIASES", "_candidate_certification_sources", "_classify_role_and_employment_preferences", "_normalize_availability_value", "_normalize_certifications", "_normalize_opportunity_type", "_normalize_preferred_roles", "_normalize_profile_text", "_normalize_projects", "_normalize_skills", "_sanitize_profile_field_mapping"]

"""Map of the candidate's own resume: every part, labelled.

Fix My Resume's Eve and the "Edit on resume" boxes work on this map. The
uploaded PDF is split into parts that each point at their exact characters
on the page:

- header: name, headline, email, phone, location, links
- sections, found by their heading (known names, or a line styled like the
  resume's other headings: "Languages", "Awards", ...)
- entries (a role, project or degree) with their header fields (title,
  company, dates, location), bullets (wrapped lines kept with their bullet)
  and description text
- skills (one part per skill), and the items of simple lists

The layout decides, not the wording alone: rows are grouped by baseline
inside one page column, a new entry starts only at a heading-styled row,
and a line is never moved across a section heading or a column. What the
map cannot place with confidence is marked ``sure=False`` (Eve asks instead
of guessing, and the page shows no box for it).

Keys stay compatible with the section view (``pdf_outline``): sections,
entries and bullets are keyed by their first line, skills by line and index.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

import fitz

from .pdf_inplace_editor import (
    _HEADING_KEYS,
    BULLET_CHARS,
    Line,
    Style,
    _Composer,
    heading_key,
    heading_text,
)

# Sections made of entries (a heading row, then bullets or text).
ENTRY_SECTIONS = {"work_experience", "projects", "education", "volunteering"}
# Simple lists: every row (or bullet) is one item.
LIST_SECTIONS = {
    "certifications",
    "languages",
    "achievements",
    "interests",
    "publications",
    "references",
    "activities",
    "other",
}
# Headings the editor does not edit by section, but the map must know so
# their lines never join the section above.
OTHER_HEADINGS = {
    "languages": ("languages", "language", "language skills", "languages known"),
    "achievements": (
        "achievements",
        "awards",
        "honors",
        "honours",
        "awards and honors",
        "awards and achievements",
        "accomplishments",
        "key achievements",
    ),
    "interests": (
        "interests",
        "hobbies",
        "hobbies and interests",
        "personal interests",
    ),
    "volunteering": ("volunteering", "volunteer experience", "volunteer work"),
    "publications": ("publications", "research", "papers"),
    "references": ("references", "referees"),
    "contact": (
        "contact",
        "contact info",
        "contact information",
        "contact details",
        "personal details",
        "personal information",
        "personal info",
    ),
    "activities": (
        "activities",
        "extracurricular activities",
        "extra curricular activities",
        "leadership",
        "leadership and activities",
        "positions of responsibility",
    ),
    "other": ("declaration", "strengths", "additional information", "misc"),
}


def _closest_heading(key: str) -> str | None:
    """The section a misspelt or glyph-broken heading most likely names."""
    if len(key) < 6:
        return None
    best, best_ratio = None, 0.0
    for alias, section in _ALL_HEADING_KEYS.items():
        if abs(len(alias) - len(key)) > 4:
            continue
        ratio = SequenceMatcher(None, key, alias).ratio()
        if ratio > best_ratio:
            best, best_ratio = section, ratio
    return best if best_ratio >= 0.8 else None


_OTHER_KEYS = {
    re.sub(r"[^a-z]", "", alias): section
    for section, aliases in OTHER_HEADINGS.items()
    for alias in aliases
}
_ALL_HEADING_KEYS = {**_HEADING_KEYS, **_OTHER_KEYS}

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
LINK = re.compile(
    r"(?:https?://|www\.|linkedin|github\.com|gitlab\.com|behance\.net|dribbble"
    r"|medium\.com|kaggle\.com|portfolio"
    r"|[a-z0-9-]+\.(?:com|io|dev|me|in|org|net|ai|app|co|site|tech|xyz|page|vercel"
    r"|netlify|github\.io|pages\.dev)"
    r"(?:/|$))",
    re.IGNORECASE,
)
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATE = rf"(?:{_MONTH}\s*\d{{4}}|\d{{1,2}}\s*/\s*\d{{2,4}}|\d{{4}})"
DATE_RANGE = re.compile(
    rf"{_DATE}\s*(?:-|–|—|to|until)\s*(?:{_DATE}|present|current|now|today|ongoing)"
    rf"|^\s*{_DATE}\s*$|(?:since|from)\s+{_DATE}",
    re.IGNORECASE,
)
_PLACE = r"[A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){0,3}"
# "Boston, MA", "San Francisco CA", "Bengaluru, India", "Remote".
LOCATION = re.compile(
    rf"^(?:remote|hybrid|on-?site|{_PLACE}(?:,\s*{_PLACE}|\s+[A-Z]{{2}}))"
    r"(?:\s*\((?:remote|hybrid)\))?$",
)
# A line that is only a date or a range: "-  2022", "2018 - 2022".
DATE_ONLY = re.compile(
    rf"^\s*(?:{_DATE})(?:\s*(?:-|–|—|to)\s*(?:{_DATE}|present|current|now))?\s*$",
    re.IGNORECASE,
)
DEGREE = re.compile(
    r"\b(?:b\.?\s?tech|b\.?\s?e\.?(?=[\s,(]|$)|b\.?\s?sc|b\.?\s?com|b\.?\s?a\.?(?=[\s,(]|$)"
    r"|b\.?\s?s\.?(?=[\s,(]|$)|b\.?\s?s\.?(?=[\s,(]|$)|b\.?\s?ed|b\.?\s?des|bachelor|master|m\.?\s?tech|m\.?\s?sc|m\.?\s?s\.?(?=[\s,(]|$)"
    r"|m\.?\s?a\.?(?=[\s,(]|$)|m\.?\s?des|mba|ph\.?\s?d|diploma|associate degree"
    r"|intermediate|class\s+(?:x|xii|10|12)\b|ssc|hsc|10th|12th|high school"
    r"|higher secondary|matriculation|cbse|icse|puc)",
    re.IGNORECASE,
)
# "Technologies: Python, FastAPI" inside an entry: a detail, not a heading.
_DETAIL = re.compile(r"^[A-Z][\w&/+. -]{1,30}:\s*\S")
# "Working Knowledge: ..." at the start of a skills line.
_GROUP_LABEL = re.compile(r"^\s*([^:,;|]{1,40}?)\s*:\s*")
# A full address: a postcode, several commas, or a country.
_COUNTRY_OR_PIN = re.compile(
    r"\b\d{5,6}\b|\b(?:india|usa|united states|uk|united kingdom"
    r"|canada|australia|germany|uae|singapore|nigeria|japan|spain)\b",
    re.IGNORECASE,
)
_ADDRESS = re.compile(rf"{_COUNTRY_OR_PIN.pattern}|(?:[^,]+,){{2,}}", re.IGNORECASE)
# Proficiency words beside a skill ("Python   Skillful"): not skills.
LEVELS = {
    "beginner",
    "elementary",
    "intermediate",
    "advanced",
    "expert",
    "proficient",
    "skillful",
    "skilled",
    "experienced",
    "familiar",
    "basic",
    "good",
    "excellent",
    "fluent",
    "native",
    "conversational",
    "professional",
    "working",
    "novice",
}
_SKILL_SPLIT = re.compile(r"\s*(?:,|;|\||•|·)\s*")


def _depth(text: str) -> int:
    """How many brackets are still open at the end of ``text``."""
    depth = 0
    for ch in text:
        depth += ch in "([{"
        depth -= ch in ")]}" and depth > 0
    return depth


def _split_skills(text: str, begin: int) -> list[tuple[int, int]]:
    """Ranges of the skills in ``text[begin:]``, never cut inside brackets:
    "AWS (EC2, S3, VPC, IAM)" is one skill."""
    ranges, start = [], begin
    for match in _SKILL_SPLIT.finditer(text, begin):
        if _depth(text[start : match.start()]) > 0:
            continue
        ranges.append((start, match.start()))
        start = match.end()
    ranges.append((start, len(text)))
    return ranges


# A header line split into its pieces: "City | +1 415 | a@b.com".
_PIECE_SPLIT = re.compile(r"\s*[|•·⋅∙◦♦]\s*|\s{3,}")
_FIELD_SPLIT = re.compile(r"\s+[|•·]\s+|\s+[–—]\s+|\s{3,}")
_LABEL_PREFIX = re.compile(
    r"^(?:e-?mail|phone|mobile|mob|tel|cell|linkedin|github|website|web|"
    r"portfolio|address|location)\s*[:\-]\s*",
    re.IGNORECASE,
)


@dataclass
class Part:
    """One labelled part of the resume and the characters it covers."""

    id: str
    kind: str  # header field | section | entry | field | bullet | text | skill | item
    section: str | None
    spans: list[tuple[Any, int, int]] = field(default_factory=list)
    role: str | None = None  # field: title_or_company | dates | location; group
    children: list[Part] = field(default_factory=list)
    sure: bool = True
    text: str = ""
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "section": self.section,
            "role": self.role,
            "text": self.text,
            "label": self.label or self.text,
            "sure": self.sure,
            "children": [child.to_dict() for child in self.children],
        }


def _sig(style: Style) -> tuple[Any, ...]:
    """A style without its page: headings repeat their look on every page."""
    return (
        style.font,
        round(style.size, 1),
        tuple(round(c, 2) for c in style.color),
        style.bold,
        style.italic,
    )


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


@dataclass
class _Row:
    lines: list[Line]
    region: str

    @property
    def first(self) -> Line:
        return self.lines[0]

    @property
    def text(self) -> str:
        return " ".join(line.text.strip() for line in self.lines)


class _Mapper:
    upper_headings = False

    def __init__(self, composer: _Composer, hints: dict[str, Any] | None = None):
        self.composer = composer
        self.model = composer.model
        self.hints = hints or {}
        order = [ln for ln in self.model.reading_order() if ln.text.strip()]
        # A bullet glyph set as a line of its own ("●" in a tiny font, its
        # baseline off the text's) belongs to the line right of it.
        self.glyph_bullets: set[int] = set()
        glyphs = set()
        for mark in order:
            if len(mark.text.strip()) != 1 or mark.text.strip() not in BULLET_CHARS:
                continue
            middle = (mark.y0 + mark.y1) / 2
            owner = next(
                (
                    ln
                    for ln in order
                    if ln is not mark
                    and ln.page == mark.page
                    and ln.y0 <= middle <= ln.y1
                    and 0 <= ln.x0 - mark.x1 <= 25
                ),
                None,
            )
            if owner is not None:
                glyphs.add(mark.id)
                self.glyph_bullets.add(owner.id)
        self.order = [ln for ln in order if ln.id not in glyphs]
        styles: Counter[Any] = Counter()
        for line in self.order:
            for ch in line.chars:
                if ch.c.strip():
                    styles[_sig(ch.style)] += 1
        self.body = styles.most_common(1)[0][0] if styles else None
        self.body_size = self.body[1] if self.body else 10.0
        self.rows_of: dict[int, _Row] = {}
        self._rows()

    # -- rows ------------------------------------------------------------------

    def _rows(self) -> None:
        """Lines of one page column sharing a baseline form a row."""
        for line in self.order:
            region = line.region if line.region in {"L", "R"} else "C"
            row = next(
                (
                    r
                    for r in {id(v): v for v in self.rows_of.values()}.values()
                    if r.region == region
                    and r.first.page == line.page
                    and abs(r.first.baseline - line.baseline) < 1.6
                ),
                None,
            )
            if row is None:
                row = _Row([line], region)
            else:
                row.lines.append(line)
                row.lines.sort(key=lambda ln: ln.x0)
            self.rows_of[line.id] = row

    def _is_body(self, line: Line) -> bool:
        start = line.text_start()
        return _sig(line.dominant_style(start)) == self.body

    def _starts_bullet(self, line: Line) -> bool:
        if line.id in self.glyph_bullets:
            return True
        try:
            return self.composer.starts_bullet(line)
        except Exception:  # noqa: BLE001 - a line outside the page flows
            return line.has_text_bullet()

    # -- sections --------------------------------------------------------------

    def _heading_key(self, line: Line, known: set[tuple[Any, ...]]) -> str | None:
        text = _clean(heading_text(line))
        if line.heading:
            return line.heading  # the reader checked it stands on its own
        row = self.rows_of[line.id]
        # Icons beside a heading are not text of its row.
        mates = [
            ln for ln in row.lines if ln.id != line.id and re.search(r"\w\w", ln.text)
        ]
        if mates or not 3 <= len(text) <= 40 or re.search(r"\d|@", text):
            return None
        if text.endswith((".", ",", ";")) or len(text.split()) > 4:
            return None
        if self._starts_bullet(line):
            return None
        sig = _sig(line.dominant_style())
        key = heading_key(text)
        alias = _OTHER_KEYS.get(key)
        stands_out = (
            sig in known
            or sig[3]
            or text.isupper()
            or sig[1] > self.body_size + 0.5
            or (self.body is not None and sig[2] != self.body[2])
        )
        if alias and stands_out:
            return alias
        if not known or sig not in known:
            return None
        # Looks exactly like the resume's headings: a broken glyph or a typo
        # ("Professional su  arm", "Eyxerience") still names a section.
        close = _closest_heading(key)
        if close:
            return close
        # An unknown heading in the same style and the same case pattern
        # ("FREELANCE" under "EXPERIENCE"; not "Freelance" under it).
        if self.upper_headings and not text.isupper():
            return None
        if text.isupper() or text.istitle():
            return "other"
        return None

    def sections(self) -> list[tuple[str, Line | None, list[Line]]]:
        known = {_sig(ln.dominant_style()) for ln in self.order if ln.heading}
        named = [heading_text(ln) for ln in self.order if ln.heading]
        self.upper_headings = bool(named) and all(t.strip().isupper() for t in named)
        current: dict[str, int] = {}
        found: list[tuple[str, Line | None, list[Line]]] = []
        header: list[Line] = []
        last_global: int | None = None
        for line in self.order:
            region = line.region if line.region in {"L", "R"} else "C"
            key = self._heading_key(line, known)
            if key:
                found.append((key, line, []))
                current[region] = len(found) - 1
                last_global = len(found) - 1
                continue
            index = current.get(region)
            if index is None and region == "C":
                index = last_global
            if index is None:
                header.append(line)
            else:
                found[index][2].append(line)
        return [("header", None, header), *found]

    # -- header and contact ----------------------------------------------------

    def _pieces(self, line: Line) -> list[tuple[int, int, str]]:
        text = line.text
        pieces, start = [], line.text_start() if line.has_text_bullet() else 0
        for match in _PIECE_SPLIT.finditer(text):
            if match.start() > start:
                pieces.append((start, match.start()))
            start = match.end()
        if start < len(text):
            pieces.append((start, len(text)))
        result = []
        for a, b in pieces:
            piece = text[a:b]
            # Icons before a contact detail (phone, envelope glyphs).
            lead = len(piece) - len(piece.lstrip())
            while lead < len(piece) and not (
                piece[lead].isalnum() or piece[lead] in "+(@"
            ):
                lead += 1
            trail = len(piece.rstrip())
            if lead < trail:
                result.append((a + lead, a + trail, piece[lead:trail]))
        return result

    def _lead(self, line: Line) -> str:
        """The first piece of a line ("RAHUL VERMA" of "RAHUL VERMA | ...")."""
        pieces = self._pieces(line)
        return pieces[0][2] if pieces else _clean(line.text)

    @staticmethod
    def _name_lines(name: Line, candidates: list[Line]) -> list[Line]:
        """The name line and any line of the same look stacked with it
        ("PRIYA" over "SHARMA")."""
        sig = _sig(name.dominant_style())
        group = [name]
        for below in (True, False):
            edge = name
            while True:

                def gap(line: Line, edge: Line = edge, below: bool = below) -> float:
                    return line.y0 - edge.y1 if below else edge.y0 - line.y1

                near = [
                    ln
                    for ln in candidates
                    if all(ln.id != g.id for g in group)
                    and ln.page == edge.page
                    and _sig(ln.dominant_style()) == sig
                    and abs(ln.x0 - edge.x0) < 2
                    and -0.3 * edge.size <= gap(ln) < 0.8 * edge.size
                ]
                if not near:
                    break
                edge = near[0]
                group.append(edge)
        return sorted(group, key=lambda ln: (ln.page, ln.y0))

    @staticmethod
    def _contact_kind(piece: str) -> str | None:
        value = _LABEL_PREFIX.sub("", piece).strip()
        if EMAIL.search(value):
            return "email"
        digits = re.sub(r"\D", "", value)
        if len(digits) >= 7 and re.fullmatch(r"[\d\s().+\-/ext]+", value, re.I):
            return "phone"
        if LINK.search(value) and " " not in value.strip():
            return "link"
        if LOCATION.match(value) and len(value) <= 40:
            return "location"
        if _ADDRESS.search(value) and len(value) <= 90 and not LINK.search(value):
            return "location"  # "12 MG Road, Indiranagar, Bengaluru 560038"
        return None

    def header(self, lines: list[Line], contact: list[Line]) -> list[Part]:
        parts: list[Part] = []
        page0 = [ln for ln in lines if ln.page == 0]
        candidates = [
            ln
            for ln in (page0 or [ln for ln in self.order if ln.page == 0])
            if not re.search(r"\d|@", self._lead(ln))
            and 1 <= len(self._lead(ln).split()) <= 5
            and not ln.heading
        ]
        name = max(candidates, key=lambda ln: ln.size, default=None)
        if name is not None and name.size < self.body_size + 1:
            name = None  # no line stands out: do not guess a name
        names = self._name_lines(name, candidates) if name is not None else []
        # "RAHUL VERMA | Data Engineer": the name is the first piece only.
        rest_of: dict[int, int] = {}
        spans = []
        for ln in names:
            pieces = self._pieces(ln)
            if len(names) == 1 and len(pieces) > 1:
                spans.append((ln.id, pieces[0][0], pieces[0][1]))
                rest_of[ln.id] = pieces[1][0]
            else:
                spans.append((ln.id, ln.text_start(), len(ln.text.rstrip())))
        if names:
            parts.append(
                Part(
                    "name",
                    "name",
                    "header",
                    spans,
                    text=" ".join(
                        _clean(self.model.lines[i].text[a:b]) for i, a, b in spans
                    ),
                )
            )
        named = {ln.id for ln in names if ln.id not in rest_of}
        headline_done = False
        for line in [*lines, *contact]:
            if line.id in named:
                continue
            pieces = [
                piece
                for piece in self._pieces(line)
                if piece[0] >= rest_of.get(line.id, 0)
            ]
            kinds = [self._contact_kind(piece) for _a, _b, piece in pieces]
            if pieces and not any(kinds) and line in lines:
                # "Backend Engineer · Distributed Systems": one headline.
                a, b = pieces[0][0], pieces[-1][1]
                pieces, kinds = [(a, b, line.text[a:b])], [None]
            for (a, b, piece), kind in zip(pieces, kinds, strict=True):
                if kind and kind != "location":
                    # "Phone: +91 98..." -> the part is the number only.
                    label = _LABEL_PREFIX.match(piece)
                    if label:
                        a, piece = a + label.end(), piece[label.end() :]
                if kind is None and len(piece.split()) > 14:
                    kind = "text"  # a summary written into the header
                elif kind is None and line in lines and not headline_done:
                    kind, headline_done = "headline", True
                parts.append(
                    Part(
                        f"{kind or 'contact'}:{line.id}:{a}",
                        kind or "contact",
                        "header",
                        [(line.id, a, b)],
                        text=piece,
                        sure=kind not in {None, "text"},
                    )
                )
        return parts

    # -- section bodies ----------------------------------------------------------

    def _section_rows(self, lines: list[Line]) -> list[_Row]:
        rows: list[_Row] = []
        for line in lines:
            row = self.rows_of[line.id]
            if not rows or rows[-1] is not row:
                if row in rows:
                    continue
                rows.append(row)
        # Only this section's lines of each row (a row never spans sections).
        ids = {ln.id for ln in lines}
        return [
            _Row([ln for ln in row.lines if ln.id in ids], row.region)
            for row in rows
            if any(ln.id in ids for ln in row.lines)
        ]

    def _spans(self, row: _Row) -> list[tuple[Any, int, int]]:
        return [(ln.id, ln.text_start(), len(ln.text.rstrip())) for ln in row.lines]

    def _bare(self, line: Line) -> str:
        return line.text[line.text_start() :].strip()

    def _date_only(self, row: _Row) -> bool:
        return all(DATE_ONLY.match(self._bare(ln)) for ln in row.lines)

    def _close_below(self, upper: _Row, lower: _Row) -> bool:
        """``lower`` wraps ``upper``: tight below it and lined up with it."""
        if lower.first.page != upper.first.page:
            return lower.first.x0 >= upper.first.x0 - 3
        gap = lower.first.y0 - upper.first.y1
        text_x = upper.first.chars[upper.first.text_start()].x0
        return gap < 0.9 * lower.first.size and (
            lower.first.x0 >= text_x - 3 or abs(lower.first.x0 - upper.first.x0) < 3
        )

    def _kinds(self, section: str, rows: list[_Row]) -> list[str]:
        """header | bullet | detail | text | cont (a wrap of the row above)."""
        kinds = []
        for row in rows:
            bare = self._bare(row.first)
            if self._date_only(row):
                kind = "header"  # "-  2022": a date with a dash is no bullet
            elif row.text.strip().endswith(":") and len(row.text.split()) <= 5:
                kind = "detail"  # "Roles and Responsibilities:" inside the role
            elif self._starts_bullet(row.first):
                kind = "bullet"
            elif (
                _DETAIL.match(bare)
                and self._is_body(row.first)
                and not DATE_RANGE.search(row.text)
            ):
                kind = "detail"  # "Technologies: Python, FastAPI"
            elif section == "education":
                kind = "header"
            elif any(DATE_RANGE.search(ln.text) for ln in row.lines) or any(
                not self._is_body(ln) for ln in row.lines
            ):
                kind = "header"
            else:
                kind = "body"
            kinds.append(kind)
        for i, row in enumerate(rows):
            if kinds[i] != "body":
                continue
            if (
                i
                and kinds[i - 1] in {"bullet", "detail", "text", "cont"}
                and self._close_below(rows[i - 1], row)
            ):
                kinds[i] = "cont"
                continue
            text = row.text.strip()
            short = len(text.split()) <= 8 and not text.endswith((".", ";", ":"))
            after = kinds[i + 1] if i + 1 < len(kinds) else None
            if short and (i == 0 or kinds[i - 1] == "header" or after == "header"):
                kinds[i] = "header"  # "KIT Karlsruhe", "Infoz IT - Hyderabad"
            else:
                kinds[i] = "text"
        return kinds

    def _role(self, row: _Row, section: str) -> str:
        if self._date_only(row):
            return "date"
        if section == "education" and DEGREE.search(row.text):
            return "degree"
        return "other"

    def _split_block(self, block: list[_Row], section: str) -> list[list[_Row]]:
        """Heading rows of several entries in a row (no bullets between):
        split where the block's first row repeats (a degree, a year, or the
        same look), once the entry has more than that first row."""
        if len(block) < 2:
            return [block]
        roles = [self._role(row, section) for row in block]
        first_sig = _sig(block[0].first.dominant_style(block[0].first.text_start()))
        subs: list[list[_Row]] = [[block[0]]]
        seen = {roles[0]}
        for row, role in zip(block[1:], roles[1:], strict=True):
            sig = _sig(row.first.dominant_style(row.first.text_start()))
            if roles[0] in {"date", "degree"}:
                split = role == roles[0] and len(seen) > 1
            else:
                split = (
                    sig == first_sig
                    and len(subs[-1]) >= 2
                    and (section != "education" or "degree" in seen)
                    and (role != "date" or "date" in seen)
                )
            if split:
                subs.append([row])
                seen = {role}
            else:
                subs[-1].append(row)
                seen.add(role)
        return subs

    def _fields(self, row: _Row, section: str) -> list[Part]:
        fields = []
        for line in row.lines:
            text, start, end = line.text, line.text_start(), len(line.text.rstrip())
            # Date ranges stay whole: "Aug 2025 – Present" is one field.
            dates = [m.span() for m in DATE_RANGE.finditer(text, start)]
            cuts = [start]
            for match in _FIELD_SPLIT.finditer(text, start):
                if any(a <= match.start() < b for a, b in dates):
                    continue
                cuts += [match.start(), match.end()]
            cuts.append(end)
            for a, b in zip(cuts[::2], cuts[1::2], strict=False):
                piece = text[a:b].strip(" ,|")
                if not piece:
                    continue
                a = text.find(piece, a)
                if DATE_RANGE.search(piece) and len(piece) <= 40:
                    role = "dates"
                elif LOCATION.match(piece):
                    role = "location"
                else:
                    role = "title_or_company"
                fields.append(
                    Part(
                        f"field:{line.id}:{a}",
                        "field",
                        section,
                        [(line.id, a, a + len(piece))],
                        role=role,
                        text=piece,
                    )
                )
        return fields

    def entries(self, section: str, lines: list[Line]) -> list[Part]:
        rows = self._section_rows(lines)
        if not rows:
            return []
        kinds = self._kinds(section, rows)
        if "header" not in kinds:
            return self.items(section, lines)
        entries: list[Part] = []
        entry: Part | None = None
        last: Part | None = None  # the bullet or text a wrap continues
        index = 0
        while index < len(rows):
            row, kind = rows[index], kinds[index]
            if kind == "header":
                end = index
                while end < len(rows) and kinds[end] == "header":
                    end += 1
                for sub in self._split_block(rows[index:end], section):
                    entry = Part(f"entry:{sub[0].first.id}", "entry", section)
                    entries.append(entry)
                    for sub_row in sub:
                        entry.children.extend(self._fields(sub_row, section))
                        entry.spans.extend(self._spans(sub_row))
                last, index = None, end
                continue
            if entry is None:
                # Text before the first entry heading: no entry can be named.
                entry = Part(f"entry:{row.first.id}", "entry", section, sure=False)
                entries.append(entry)
            spans = self._spans(row)
            entry.spans.extend(spans)
            if kind == "cont" and last is not None:
                last.spans.extend(spans)
            elif kind == "bullet":
                last = Part(f"bullet:{row.first.id}", "bullet", section, spans)
                entry.children.append(last)
            else:
                last = Part(f"text:{row.first.id}", "text", section, spans)
                entry.children.append(last)
            index += 1
        for entry in entries:
            self._label(entry)
        return entries

    def items(self, section: str, lines: list[Line]) -> list[Part]:
        rows = self._section_rows(lines)
        items: list[Part] = []
        previous: _Row | None = None
        current: Part | None = None
        bulleted = False
        for row in rows:
            spans = self._spans(row)
            starts = self._starts_bullet(row.first)
            if (
                current is not None
                and previous is not None
                and not starts
                and bulleted
                and self._close_below(previous, row)
            ):
                current.spans.extend(spans)  # a wrapped bullet item
            else:
                current = Part(f"item:{row.first.id}", "item", section, spans)
                items.append(current)
                bulleted = starts
            previous = row
        for item in items:
            self._label(item)
        return items

    # -- skills ------------------------------------------------------------------

    def _skill_groups(self, lines: list[Line]) -> list[list[Line]]:
        """Lines of one list: a wrapped "Working Knowledge: ..., Basic REST
        API" / "development, FastAPI" line pair is one group."""
        groups: list[list[Line]] = []
        # "Label: a, b, c" lines: an unlabelled line right under one wraps it.
        labelled = sum(1 for ln in lines if _GROUP_LABEL.match(self._bare(ln))) >= 2
        for line in lines:
            bare = self._bare(line)
            previous = groups[-1][-1] if groups else None
            joins = (
                previous is not None
                and not line.has_text_bullet()
                and not _GROUP_LABEL.match(bare)
                and self.rows_of[line.id] is not self.rows_of[previous.id]
                and line.page == previous.page
                and -0.3 * line.size <= line.y0 - previous.y1 < 0.9 * line.size
                and (
                    previous.text.rstrip().endswith((",", ";", "|", "("))
                    or bare[:1].islower()
                    or (
                        _GROUP_LABEL.match(self._bare(groups[-1][0]))
                        and line.x0 > groups[-1][0].x0 + 5
                    )
                    or _depth(" ".join(self._bare(ln) for ln in groups[-1])) > 0
                    or (
                        labelled and bool(_GROUP_LABEL.match(self._bare(groups[-1][0])))
                    )
                )
            )
            if joins:
                groups[-1].append(line)
            else:
                groups.append([line])
        return groups

    def skills(self, lines: list[Line]) -> list[Part]:
        parts: list[Part] = []
        rows = self._section_rows(lines)
        labels = {
            row.first.id
            for row in rows
            if len(row.lines) > 1
            and not self._is_body(row.first)
            and all(self._is_body(ln) for ln in row.lines[1:])
        }
        for group in self._skill_groups(lines):
            first = group[0]
            if first.id in labels and len(group) == 1:
                # "Cloud   AWS, Azure": a label column beside the values.
                start = first.text_start()
                parts.append(
                    Part(
                        f"group:{first.id}",
                        "skill_group",
                        "skills",
                        [(first.id, start, len(first.text.rstrip()))],
                        text=_clean(first.text),
                    )
                )
                continue
            # The group's text with the line and index of every character.
            chars: list[tuple[int, int]] = []
            text = ""
            for n, line in enumerate(group):
                if n:
                    text += " "
                    chars.append((line.id, -1))
                start = line.text_start()
                for i in range(start, len(line.text)):
                    text += line.text[i]
                    chars.append((line.id, i))
            head = _GROUP_LABEL.match(text)
            begin = 0
            if head:
                parts.append(
                    self._skill_part(
                        "group", "skill_group", text, chars, 0, head.end(1)
                    )
                )
                begin = head.end()
            for index, (a, b) in enumerate(_split_skills(text, begin)):
                token = text[a:b]
                stripped = token.strip(" .")
                if not stripped:
                    continue
                a += token.find(stripped)
                b = a + len(stripped)
                kind = "skill_level" if stripped.casefold() in LEVELS else "skill"
                parts.append(self._skill_part(str(index), kind, text, chars, a, b))
        return parts

    @staticmethod
    def _skill_part(
        key: str,
        kind: str,
        text: str,
        chars: list[tuple[int, int]],
        a: int,
        b: int,
    ) -> Part:
        value = _clean(text[a:b])
        spans: list[tuple[Any, int, int]] = []
        for line_id, i in chars[a:b]:
            if i < 0:
                continue
            if spans and spans[-1][0] == line_id and spans[-1][2] == i:
                spans[-1] = (line_id, spans[-1][1], i + 1)
            else:
                spans.append((line_id, i, i + 1))
        # Keyed by the token's own first line, as the editor finds it.
        first_line = spans[0][0] if spans else 0
        if kind == "skill_group":
            return Part(f"group:{first_line}", kind, "skills", spans, text=value)
        return Part(f"skill:{first_line}:{key}", kind, "skills", spans, text=value)

    def text(self, section: str, lines: list[Line]) -> list[Part]:
        rows = self._section_rows(lines)
        if any(self._starts_bullet(row.first) for row in rows):
            return self.items(section, lines)
        spans = [span for row in rows for span in self._spans(row)]
        if not spans:
            return []
        part = Part(f"text:{rows[0].first.id}", "text", section, spans)
        self._label(part)
        return [part]

    # -- labels ------------------------------------------------------------------

    def _text_of(self, spans: list[tuple[Any, int, int]]) -> str:
        by_id = {ln.id: ln for ln in self.order}
        return _clean(" ".join(by_id[i].text[a:b] for i, a, b in spans if i in by_id))

    def _label(self, part: Part) -> None:
        for child in part.children:
            self._label(child)
        if not part.text:
            part.text = self._text_of(part.spans)
        if part.kind == "entry":
            fields = [c.text for c in part.children if c.kind == "field"]
            part.label = ", ".join(
                c.text
                for c in part.children
                if c.kind == "field" and c.role == "title_or_company"
            ) or (fields[0] if fields else part.text[:60])

    # -- the map -------------------------------------------------------------------

    def build(self) -> list[Part]:
        sections = self.sections()
        _key, _line, header_lines = sections[0]
        contact = [
            ln for key, _h, body in sections[1:] if key == "contact" for ln in body
        ]
        parts: list[Part] = []
        if header_lines or contact:
            parts.append(
                Part(
                    "header",
                    "header",
                    "header",
                    children=self.header(header_lines, contact),
                    label="Personal info",
                )
            )
        for key, heading, body in sections[1:]:
            if heading is None:
                continue
            section = Part(
                f"section:{heading.id}",
                "section",
                key,
                [(heading.id, heading.text_start(), len(heading.text.rstrip()))],
                text=_clean(heading.text),
                label=_clean(heading.text),
            )
            if key == "contact":
                pass  # its details are listed under the header
            elif key == "skills":
                section.children = self.skills(body)
            elif key in ENTRY_SECTIONS:
                section.children = self.entries(key, body)
            elif key == "summary":
                section.children = self.text(key, body)
            else:
                section.children = self.items(key, body)
            parts.append(section)
        self._check(parts)
        return parts

    def _check(self, parts: list[Part]) -> None:
        """Cross-check entries with the parsed resume; mark doubtful ones."""
        names: dict[str, list[str]] = {}
        for key, fields in (
            ("work_experience", ("company", "title", "role", "employer")),
            ("projects", ("name", "title")),
            ("education", ("institution", "school", "degree", "university")),
        ):
            for entry in self.hints.get(key) or []:
                if isinstance(entry, dict):
                    names.setdefault(key, []).extend(
                        str(entry.get(f) or "").casefold().strip()
                        for f in fields
                        if str(entry.get(f) or "").strip()
                    )
        for section in parts:
            wanted = names.get(str(section.section))
            if not wanted:
                continue
            for entry in section.children:
                if entry.kind != "entry":
                    continue
                header = " ".join(
                    c.text for c in entry.children if c.kind == "field"
                ).casefold()
                if not any(name and name in header for name in wanted):
                    entry.sure = False


def build_pdf_map(source: bytes, hints: dict[str, Any] | None = None) -> list[Part]:
    """The resume map of a PDF upload (``hints``: its parsed resume)."""
    composer = _Composer(source, fitz.open(stream=source, filetype="pdf"), {})
    return _Mapper(composer, hints).build()


# Parts the "Edit on resume" view draws a box around, with the name shown on
# the box. Entries box their whole role; bullets and skills box themselves.
BOX_KINDS = {
    "name": "Name",
    "headline": "Headline",
    "email": "Email",
    "phone": "Phone",
    "location": "Location",
    "link": "Link",
    "section": "Section",
    "entry": "Entry",
    "bullet": "Line",
    "text": "Text",
    "item": "Item",
    "skill": "Skill",
}


def page_boxes(source: bytes) -> dict[int, list[dict[str, Any]]]:
    """Boxes of the resume's parts in page points, by page index.

    Read from the PDF that is shown, so boxes sit on the text the candidate
    sees, with this job's changes in place. A part over two pages gets a box
    on each. ``text`` is the part's wording, which an edit quotes.
    """
    composer = _Composer(source, fitz.open(stream=source, filetype="pdf"), {})
    mapper = _Mapper(composer, None)
    lines = {line.id: line for line in composer.model.lines}
    boxes: dict[int, list[dict[str, Any]]] = {}

    def add(part: Part, depth: int) -> None:
        if part.kind in BOX_KINDS and part.spans:
            by_page: dict[int, list[float]] = {}
            for line_id, start, end in part.spans:
                line = lines.get(line_id)
                if line is None:
                    continue
                chars = [ch for ch in line.chars[start:end] if ch.c.strip()]
                if not chars:
                    continue
                x0 = min(ch.x0 for ch in chars)
                x1 = max(ch.x1 for ch in chars)
                box = by_page.setdefault(line.page, [x0, line.y0, x1, line.y1])
                box[:] = [
                    min(box[0], x0),
                    min(box[1], line.y0),
                    max(box[2], x1),
                    max(box[3], line.y1),
                ]
            for page, box in by_page.items():
                boxes.setdefault(page, []).append(
                    {
                        "id": part.id,
                        "kind": part.kind,
                        "name": BOX_KINDS[part.kind],
                        "section": part.section,
                        "text": _clean(part.text),
                        "label": _clean(part.label or part.text)[:90],
                        "depth": depth,
                        "bbox": [round(v, 2) for v in box],
                    }
                )
        for child in part.children:
            add(child, depth + 1)

    for part in mapper.build():
        add(part, 0)
    return boxes


def iter_parts(parts: list[Part]):
    for part in parts:
        yield part
        yield from iter_parts(part.children)

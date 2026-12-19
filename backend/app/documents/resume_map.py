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
from typing import Any

import fitz

from .pdf_inplace_editor import Line, Style, _Composer, heading_text
from .pdf_outline import SKILL_SEPARATORS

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
_OTHER_KEYS = {
    re.sub(r"[^a-z]", "", alias): section
    for section, aliases in OTHER_HEADINGS.items()
    for alias in aliases
}

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
LINK = re.compile(
    r"(?:https?://|www\.|linkedin|github\.com|gitlab\.com|behance\.net|dribbble"
    r"|medium\.com|kaggle\.com|portfolio|[a-z0-9-]+\.(?:com|io|dev|me|in|org|net|ai)"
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
    def __init__(self, composer: _Composer, hints: dict[str, Any] | None = None):
        self.composer = composer
        self.model = composer.model
        self.hints = hints or {}
        self.order = [ln for ln in self.model.reading_order() if ln.text.strip()]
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
        alias = _OTHER_KEYS.get(re.sub(r"[^a-z]", "", text.casefold()))
        stands_out = (
            sig in known
            or sig[3]
            or text.isupper()
            or sig[1] > self.body_size + 0.5
            or (self.body is not None and sig[2] != self.body[2])
        )
        if alias and stands_out:
            return alias
        # An unknown heading looks exactly like the resume's known ones.
        if known and sig in known and (text.isupper() or text.istitle()):
            return "other"
        return None

    def sections(self) -> list[tuple[str, Line | None, list[Line]]]:
        known = {_sig(ln.dominant_style()) for ln in self.order if ln.heading}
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
                if kind is None and line in lines and not headline_done:
                    kind, headline_done = "headline", True
                parts.append(
                    Part(
                        f"{kind or 'contact'}:{line.id}:{a}",
                        kind or "contact",
                        "header",
                        [(line.id, a, b)],
                        text=piece,
                        sure=kind is not None,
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

    def _row_kind(self, row: _Row) -> str:
        if self._starts_bullet(row.first):
            return "bullet"
        if any(DATE_RANGE.search(ln.text) for ln in row.lines):
            return "header"
        if any(not self._is_body(ln) for ln in row.lines):
            return "header"
        return "body"

    def _spans(self, row: _Row) -> list[tuple[Any, int, int]]:
        return [(ln.id, ln.text_start(), len(ln.text.rstrip())) for ln in row.lines]

    def _fields(self, row: _Row, section: str) -> list[Part]:
        fields = []
        for line in row.lines:
            text, start = line.text, line.text_start()
            cuts = [start]
            for match in _FIELD_SPLIT.finditer(text, start):
                cuts += [match.start(), match.end()]
            cuts.append(len(text.rstrip()))
            for a, b in zip(cuts[::2], cuts[1::2], strict=False):
                piece = text[a:b].strip()
                if not piece:
                    continue
                if DATE_RANGE.search(piece):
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
                        [(line.id, a, b)],
                        role=role,
                        text=piece,
                    )
                )
        return fields

    def entries(self, section: str, lines: list[Line]) -> list[Part]:
        rows = self._section_rows(lines)
        kinds = [self._row_kind(row) for row in rows]
        if "header" not in kinds:
            return self.items(section, lines)
        for index in range(1, len(rows)):
            # "KIT Karlsruhe" in body style right under a degree title is a
            # detail of that heading (school, company), not a description.
            text = rows[index].text.strip()
            if (
                kinds[index] == "body"
                and kinds[index - 1] == "header"
                and len(text.split()) <= 6
                and not text.endswith((".", ";", ":"))
            ):
                kinds[index] = "header"
        entries: list[Part] = []
        entry: Part | None = None
        bullet: Part | None = None
        lead: tuple[Any, ...] | None = None
        header_rows = 0
        has_body = False
        previous: _Row | None = None
        for row, kind in zip(rows, kinds, strict=True):
            sig = _sig(row.first.dominant_style(row.first.text_start()))
            if kind == "header":
                new = (
                    entry is None
                    or has_body
                    or header_rows >= 4
                    or (sig == lead and header_rows >= 2)
                )
                if new:
                    entry = Part(f"entry:{row.first.id}", "entry", section)
                    entries.append(entry)
                    lead, header_rows, has_body = sig, 0, False
                assert entry is not None
                entry.children.extend(self._fields(row, section))
                entry.spans.extend(self._spans(row))
                header_rows += 1
                bullet = None
            else:
                if entry is None:
                    # Text before the first entry heading: it belongs to no
                    # entry the map can name.
                    entry = Part(f"entry:{row.first.id}", "entry", section, sure=False)
                    entries.append(entry)
                    lead, header_rows = None, 0
                has_body = True
                spans = self._spans(row)
                entry.spans.extend(spans)
                if kind == "bullet":
                    bullet = Part(f"bullet:{row.first.id}", "bullet", section, spans)
                    entry.children.append(bullet)
                elif bullet is not None and self._continues(previous, row, bullet):
                    bullet.spans.extend(spans)
                else:
                    bullet = None
                    entry.children.append(
                        Part(f"text:{row.first.id}", "text", section, spans)
                    )
            previous = row
        for entry in entries:
            self._label(entry)
        return entries

    def _continues(self, previous: _Row | None, row: _Row, bullet: Part) -> bool:
        if previous is None:
            return False
        first_id = bullet.spans[0][0]
        first = next(ln for ln in self.order if ln.id == first_id)
        start = first.chars[first.text_start()].x0 if first.chars else first.x0
        gap = row.first.y0 - previous.first.y1
        same_page = row.first.page == previous.first.page
        # A wrap lines up with the bullet's text, or (no hanging indent)
        # with the bullet mark itself.
        return (not same_page or gap < 0.9 * row.first.size) and (
            row.first.x0 >= start - 3 or abs(row.first.x0 - first.x0) < 3
        )

    def items(self, section: str, lines: list[Line]) -> list[Part]:
        rows = self._section_rows(lines)
        items: list[Part] = []
        previous: _Row | None = None
        current: Part | None = None
        for row in rows:
            spans = self._spans(row)
            starts = self._starts_bullet(row.first)
            if (
                current is not None
                and not starts
                and current.kind == "item"
                and self._wraps(previous, row, current)
            ):
                current.spans.extend(spans)
            else:
                current = Part(f"item:{row.first.id}", "item", section, spans)
                items.append(current)
            previous = row
        for item in items:
            self._label(item)
        return items

    def _wraps(self, previous: _Row | None, row: _Row, item: Part) -> bool:
        """A continuation of a bulleted item: indented like its text, close below."""
        if previous is None:
            return False
        first_id = item.spans[0][0]
        first = next(ln for ln in self.order if ln.id == first_id)
        if not self._starts_bullet(first):
            return False
        return self._continues(previous, row, item)

    def skills(self, lines: list[Line]) -> list[Part]:
        parts: list[Part] = []
        labels = {
            row.first.id
            for row in self._section_rows(lines)
            if len(row.lines) > 1
            and not self._is_body(row.first)
            and all(self._is_body(ln) for ln in row.lines[1:])
        }
        for line in lines:
            if line.id in labels:
                # "Cloud   AWS, Azure": a label column beside the values.
                start = line.text_start()
                parts.append(
                    Part(
                        f"group:{line.id}",
                        "skill_group",
                        "skills",
                        [(line.id, start, len(line.text.rstrip()))],
                        text=_clean(line.text),
                    )
                )
                continue
            body = line.text[line.text_start() :]
            offset = line.text_start()
            head, colon, rest = body.partition(":")
            values, base = (
                (rest, offset + len(head) + 1)
                if colon and len(head) <= 40
                else (body, offset)
            )
            if colon and len(head) <= 40:
                parts.append(
                    Part(
                        f"group:{line.id}",
                        "skill_group",
                        "skills",
                        [(line.id, offset, offset + len(head))],
                        text=head.strip(),
                    )
                )
            position = 0
            for index, token in enumerate(SKILL_SEPARATORS.split(values)):
                found = values.find(token, position)
                position = found + len(token)
                stripped = token.strip(" .")
                if not stripped:
                    continue
                lead = token.find(stripped)
                start = base + found + lead
                parts.append(
                    Part(
                        f"skill:{line.id}:{index}",
                        "skill",
                        "skills",
                        [(line.id, start, start + len(stripped))],
                        text=stripped,
                    )
                )
        return parts

    def text(self, section: str, lines: list[Line]) -> list[Part]:
        rows = self._section_rows(lines)
        if any(self._starts_bullet(row.first) for row in rows):
            return self.items(section, lines)
        spans = [span for row in rows for span in self._spans(row)]
        if not spans:
            return []
        return [Part(f"text:{rows[0].first.id}", "text", section, spans)]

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


def iter_parts(parts: list[Part]):
    for part in parts:
        yield part
        yield from iter_parts(part.children)

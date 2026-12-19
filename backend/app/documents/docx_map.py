"""Map of a DOCX resume: the Word counterpart of ``resume_map``.

A Word file has no positions, only paragraphs: their style (Heading 1,
Title, List Bullet), bold and italic runs, sizes, tabs and tables. Each
paragraph is one row of the map. Paragraphs are read in document order:
the page header first, then the body, and a layout table cell by cell
(left column, then right), as a reader sees it.

Parts point at characters of a paragraph: spans are ``(key, start, end)``
where ``key`` is ``p:<n>`` for the n-th body paragraph (the section view's
own keys) or ``t:<table>:<row>:<cell>:<n>`` inside a table and
``h:<section>:<n>`` in a page header.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from docx.document import Document as DocumentType
from docx.table import Table
from docx.text.paragraph import Paragraph

from .docx_outline import _is_bullet
from .pdf_inplace_editor import _heading_section
from .pdf_outline import SKILL_SEPARATORS
from .resume_map import (
    _FIELD_SPLIT,
    _GROUP_LABEL,
    _LABEL_PREFIX,
    _OTHER_KEYS,
    _PIECE_SPLIT,
    DATE_RANGE,
    DEGREE,
    ENTRY_SECTIONS,
    LEVELS,
    LOCATION,
    Part,
    _clean,
    _Mapper,
    _split_skills,
)

# Header pieces: the PDF splitters plus line breaks and tabs inside a
# paragraph ("Vaibhav Karemgar<br>Secunderabad, India").
_HEADER_SPLIT = re.compile(rf"{_PIECE_SPLIT.pattern}|\s*[\n\t\v]\s*")
_BULLET_LEAD = re.compile(r"^[\s•▪◦●○■□➢►\-–*·]+")


@dataclass
class _Para:
    key: str
    paragraph: Paragraph
    text: str
    sig: tuple[Any, ...]
    size: float
    style: str
    bullet: bool

    @property
    def start(self) -> int:
        match = _BULLET_LEAD.match(self.text) if self.bullet else None
        return match.end() if match else len(self.text) - len(self.text.lstrip())

    @property
    def end(self) -> int:
        return len(self.text.rstrip())


def _run_sig(paragraph: Paragraph) -> tuple[tuple[Any, ...], float]:
    """The look of most of a paragraph's text: (bold, italic, size), size."""
    style_font = paragraph.style.font if paragraph.style is not None else None
    counts: Counter[tuple[Any, ...]] = Counter()
    sizes: list[float] = []
    for run in paragraph.runs:
        if not run.text.strip():
            continue
        font = run.font
        size = font.size or (style_font.size if style_font else None)
        points = size.pt if size is not None else 11.0
        bold = (
            font.bold if font.bold is not None else bool(style_font and style_font.bold)
        )
        italic = (
            font.italic
            if font.italic is not None
            else bool(style_font and style_font.italic)
        )
        counts[(bool(bold), bool(italic), round(points, 1))] += len(run.text)
        sizes.append(points)
    if not counts:
        return (False, False, 11.0), 11.0
    sig = counts.most_common(1)[0][0]
    return sig, max(sizes)


def _cells(table: Table, t: int) -> Iterator[tuple[str, Paragraph]]:
    """A layout table read column by column, as the eye reads it."""
    rows = table.rows
    columns = max((len(row.cells) for row in rows), default=0)
    seen: set[int] = set()
    for c in range(columns):
        for r, row in enumerate(rows):
            if c >= len(row.cells):
                continue
            cell = row.cells[c]
            if id(cell._tc) in seen:
                continue
            seen.add(id(cell._tc))
            for n, paragraph in enumerate(cell.paragraphs):
                yield f"t:{t}:{r}:{c}:{n}", paragraph
            for inner_index, inner in enumerate(cell.tables):
                yield from _cells(inner, t * 100 + inner_index + 1)


def _paragraphs(document: DocumentType) -> Iterator[tuple[str, Paragraph]]:
    for s, section in enumerate(document.sections):
        for n, paragraph in enumerate(section.header.paragraphs):
            yield f"h:{s}:{n}", paragraph
    body_index = 0
    tables = 0
    for element in document.element.body.iterchildren():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "p":
            yield f"p:{body_index}", Paragraph(element, document)
            body_index += 1
        elif tag == "tbl":
            yield from _cells(Table(element, document), tables)
            tables += 1


class DocxMapper:
    def __init__(self, document: DocumentType, hints: dict[str, Any] | None = None):
        self.hints = hints or {}
        self.order: list[_Para] = []
        for key, paragraph in _paragraphs(document):
            text = paragraph.text.replace("\t", "   ")
            if not text.strip():
                continue
            sig, size = _run_sig(paragraph)
            style = getattr(paragraph.style, "name", "") or ""
            self.order.append(
                _Para(key, paragraph, text, sig, size, style, _is_bullet(paragraph))
            )
        counts: Counter[tuple[Any, ...]] = Counter()
        for para in self.order:
            counts[para.sig] += len(para.text)
        self.body = counts.most_common(1)[0][0] if counts else (False, False, 11.0)
        self.by_key = {para.key: para for para in self.order}

    def _span(self, para: _Para) -> tuple[str, int, int]:
        return (para.key, para.start, para.end)

    # -- sections --------------------------------------------------------------

    def _heading_key(self, para: _Para) -> str | None:
        text = _clean(para.text)
        if para.bullet or not 3 <= len(text) <= 40 or re.search(r"\d|@", text):
            return None
        styled = para.style.casefold().startswith(("heading", "title")) or (
            para.sig[0] or text.isupper() or para.sig[2] > self.body[2] + 0.5
        )
        if not styled:
            return None
        known = _heading_section(text)
        if known:
            return known
        alias = _OTHER_KEYS.get(re.sub(r"[^a-z]", "", text.casefold()))
        if alias:
            return alias
        if para.style.casefold().startswith("heading 1") and len(text.split()) <= 4:
            return "other"
        return None

    @staticmethod
    def _column(key: str) -> str:
        """``t:<table>:<row>:<cell>:<n>`` -> ``t:<table>:<cell>``."""
        parts = key.split(":")
        return f"t:{parts[1]}:{parts[3]}" if parts[0] == "t" else "body"

    def sections(self) -> list[tuple[str, _Para | None, list[_Para]]]:
        found: list[tuple[str, _Para | None, list[_Para]]] = [("header", None, [])]
        keys = {para.key: self._heading_key(para) for para in self.order}
        # A table whose cells hold section headings is the page layout: each
        # of its columns starts on its own, like a PDF column. Any other
        # table (a "Company | Dates" row) stays inside its section.
        layout = {
            self._column(key).rsplit(":", 1)[0]
            for key, heading in keys.items()
            if heading and key.startswith("t:")
        }
        current: dict[str, int] = {}
        last = 0
        for para in self.order:
            column = self._column(para.key)
            if column.rsplit(":", 1)[0] not in layout:
                column = "body"
            key = keys[para.key]
            if key == "other" and len(found) == 1:
                key = None  # the name in a heading style, above every section
            if key:
                found.append((key, para, []))
                current[column] = last = len(found) - 1
                continue
            index = current.get(column, last if column == "body" else 0)
            found[index][2].append(para)
        return found

    # -- header ------------------------------------------------------------------

    def _pieces(self, para: _Para) -> list[tuple[int, int, str]]:
        text, result, start = para.text, [], para.start
        bounds = []
        for match in _HEADER_SPLIT.finditer(text):
            if match.start() > start:
                bounds.append((start, match.start()))
            start = match.end()
        if start < len(text):
            bounds.append((start, len(text)))
        for a, b in bounds:
            piece = text[a:b]
            lead = len(piece) - len(piece.lstrip())
            while lead < len(piece) and not (
                piece[lead].isalnum() or piece[lead] in "+(@"
            ):
                lead += 1
            trail = len(piece.rstrip())
            if lead < trail:
                result.append((a + lead, a + trail, piece[lead:trail]))
        return result

    def header(self, paras: list[_Para], contact: list[_Para]) -> list[Part]:
        parts: list[Part] = []
        candidates = [
            p
            for p in paras
            if not re.search(r"\d|@", p.text) and 1 <= len(_clean(p.text).split()) <= 5
        ]
        titled = [p for p in candidates if p.style.casefold() == "title"]
        name = (
            titled[0] if titled else max(candidates, key=lambda p: p.size, default=None)
        )
        if name is not None and not titled and name.size < self.body[2] + 1:
            name = None
        guessed = False
        if name is None and paras:
            # No line stands out: the first piece of the first paragraph, when
            # it reads like a name ("Vaibhav Karemgar<br>Secunderabad").
            first = self._pieces(paras[0])
            words = first[0][2].split() if first else []
            if (
                2 <= len(words) <= 4
                and all(w[:1].isupper() for w in words)
                and _Mapper._contact_kind(first[0][2]) is None
            ):
                name, guessed = paras[0], True
        headline_done = False
        for para in [*paras, *contact]:
            pieces = self._pieces(para)
            if name is not None and para.key == name.key:
                a, b, piece = pieces[0] if pieces else (para.start, para.end, para.text)
                parts.append(
                    Part(
                        "name",
                        "name",
                        "header",
                        [(para.key, a, b)],
                        text=piece,
                        sure=not guessed,
                    )
                )
                pieces = pieces[1:]
            kinds = [_Mapper._contact_kind(piece) for _a, _b, piece in pieces]
            if pieces and not any(kinds) and para in paras and not headline_done:
                a, b = pieces[0][0], pieces[-1][1]
                pieces, kinds = [(a, b, para.text[a:b].strip())], [None]
            for (a, b, piece), kind in zip(pieces, kinds, strict=True):
                label = _LABEL_PREFIX.match(piece) if kind else None
                if label:
                    a, piece = a + label.end(), piece[label.end() :]
                if kind is None and para in paras and not headline_done:
                    kind, headline_done = "headline", True
                parts.append(
                    Part(
                        f"{kind or 'contact'}:{para.key}:{a}",
                        kind or "contact",
                        "header",
                        [(para.key, a, b)],
                        text=piece,
                        sure=kind is not None,
                    )
                )
        return parts

    # -- bodies --------------------------------------------------------------------

    def _kind(self, para: _Para, section: str = "") -> str:
        if para.bullet:
            return "bullet"
        if DATE_RANGE.search(para.text) or para.sig != self.body:
            return "header"
        if section == "education" and DEGREE.search(para.text):
            return "header"
        return "body"

    def _fields(self, para: _Para, section: str) -> list[Part]:
        text, cuts = para.text, [para.start]
        for match in _FIELD_SPLIT.finditer(text, para.start):
            cuts += [match.start(), match.end()]
        cuts.append(para.end)
        fields = []
        for a, b in zip(cuts[::2], cuts[1::2], strict=False):
            piece = text[a:b].strip()
            if not piece:
                continue
            lead = text.find(piece, a)
            role = (
                "dates"
                if DATE_RANGE.search(piece)
                else "location"
                if LOCATION.match(piece)
                else "title_or_company"
            )
            fields.append(
                Part(
                    f"field:{para.key}:{lead}",
                    "field",
                    section,
                    [(para.key, lead, lead + len(piece))],
                    role=role,
                    text=piece,
                )
            )
        return fields

    def entries(self, section: str, paras: list[_Para]) -> list[Part]:
        kinds = [self._kind(p, section) for p in paras]
        for index, para in enumerate(paras[:-1]):
            # "AWS DevOps Intern Infoz IT – Hyderabad" above its description.
            text, after = _clean(para.text), _clean(paras[index + 1].text)
            if (
                kinds[index] == "body"
                and len(text.split()) <= 10
                and not text.endswith((".", ";"))
                and (kinds[index + 1] == "bullet" or len(after.split()) > 12)
            ):
                kinds[index] = "header"
        if "header" not in kinds:
            return self.items(section, paras)
        for index in range(1, len(paras)):
            text = paras[index].text.strip()
            if (
                kinds[index] == "body"
                and kinds[index - 1] == "header"
                and len(text.split()) <= 6
                and not text.endswith((".", ";", ":"))
            ):
                kinds[index] = "header"
        entries: list[Part] = []
        entry: Part | None = None
        lead: tuple[Any, ...] | None = None
        header_rows, has_body, has_degree = 0, False, False
        for para, kind in zip(paras, kinds, strict=True):
            if kind == "header":
                degree = section == "education" and bool(DEGREE.search(para.text))
                if (
                    entry is None
                    or has_body
                    or header_rows >= 4
                    or (para.sig == lead and header_rows >= 2)
                    or (degree and has_degree)
                ):
                    entry = Part(f"entry:{para.key}", "entry", section)
                    entries.append(entry)
                    lead, header_rows, has_body = para.sig, 0, False
                    has_degree = False
                has_degree = has_degree or degree
                entry.children.extend(self._fields(para, section))
                entry.spans.append(self._span(para))
                header_rows += 1
                continue
            if entry is None:
                entry = Part(f"entry:{para.key}", "entry", section, sure=False)
                entries.append(entry)
            has_body = True
            entry.spans.append(self._span(para))
            child = "bullet" if kind == "bullet" else "text"
            entry.children.append(
                Part(f"{child}:{para.key}", child, section, [self._span(para)])
            )
        for entry in entries:
            self._label(entry)
        return entries

    def items(self, section: str, paras: list[_Para]) -> list[Part]:
        items = [Part(f"item:{p.key}", "item", section, [self._span(p)]) for p in paras]
        for item in items:
            self._label(item)
        return items

    def skills(self, paras: list[_Para]) -> list[Part]:
        parts: list[Part] = []
        for para in paras:
            # A paragraph may hold several "Label: values" lines split by
            # line breaks; each line is read on its own.
            offset = para.start
            for raw in re.split(r"(\n|\v)", para.text[para.start :]):
                if raw in {"\n", "\v"} or not raw.strip():
                    offset += len(raw)
                    continue
                parts.extend(self._skill_line(para, raw, offset, len(parts)))
                offset += len(raw)
        return parts

    def _skill_line(
        self, para: _Para, line: str, offset: int, count: int
    ) -> list[Part]:
        parts: list[Part] = []
        head = _GROUP_LABEL.match(line)
        tab = re.match(r"^(\S[^\t]*?)\s{3,}(\S.*)$", line)
        begin = 0
        label: tuple[int, int] | None = None
        if head and len(head.group(1)) <= 40:
            label, begin = head.span(1), head.end()
        elif tab and len(tab.group(1)) <= 40 and SKILL_SEPARATORS.search(tab.group(2)):
            label, begin = tab.span(1), tab.start(2)
        if label:
            parts.append(
                Part(
                    f"group:{para.key}:{offset + label[0]}",
                    "skill_group",
                    "skills",
                    [(para.key, offset + label[0], offset + label[1])],
                    text=line[label[0] : label[1]].strip(),
                )
            )
        for index, (a, b) in enumerate(_split_skills(line, begin)):
            token = line[a:b]
            stripped = token.strip(" .\t")
            if not stripped:
                continue
            start = offset + a + token.find(stripped)
            kind = "skill_level" if stripped.casefold() in LEVELS else "skill"
            parts.append(
                Part(
                    f"skill:{para.key}:{count + index}",
                    kind,
                    "skills",
                    [(para.key, start, start + len(stripped))],
                    text=stripped,
                )
            )
        return parts

    def text(self, section: str, paras: list[_Para]) -> list[Part]:
        if any(p.bullet for p in paras):
            return self.items(section, paras)
        if not paras:
            return []
        return [
            Part(
                f"text:{paras[0].key}",
                "text",
                section,
                [self._span(p) for p in paras],
                text=" ".join(_clean(p.text) for p in paras),
            )
        ]

    def _label(self, part: Part) -> None:
        for child in part.children:
            self._label(child)
        if not part.text:
            part.text = _clean(
                " ".join(
                    self.by_key[k].text[a:b]
                    for k, a, b in part.spans
                    if k in self.by_key
                )
            )
        if part.kind == "entry":
            names = [
                c.text
                for c in part.children
                if c.kind == "field" and c.role == "title_or_company"
            ]
            part.label = ", ".join(names) or part.text[:60]

    def build(self) -> list[Part]:
        sections = self.sections()
        header = sections[0][2]
        contact = [
            p for key, _h, body in sections[1:] if key == "contact" for p in body
        ]
        parts: list[Part] = []
        if header or contact:
            parts.append(
                Part(
                    "header",
                    "header",
                    "header",
                    children=self.header(header, contact),
                    label="Personal info",
                )
            )
        for key, heading, body in sections[1:]:
            assert heading is not None
            section = Part(
                f"section:{heading.key}",
                "section",
                key,
                [self._span(heading)],
                text=_clean(heading.text),
                label=_clean(heading.text),
            )
            if key == "skills":
                section.children = self.skills(body)
            elif key in ENTRY_SECTIONS:
                section.children = self.entries(key, body)
            elif key == "summary":
                section.children = self.text(key, body)
            elif key != "contact":
                section.children = self.items(key, body)
            parts.append(section)
        return parts


def build_docx_map(
    document: DocumentType, hints: dict[str, Any] | None = None
) -> list[Part]:
    return DocxMapper(document, hints).build()

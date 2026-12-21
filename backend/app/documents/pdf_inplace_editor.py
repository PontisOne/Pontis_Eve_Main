"""In-place editing of the candidate's own PDF resume.

The result keeps the candidate's layout, fonts, colours and lines. Approved
changes are written into the right section of the original pages instead of
onto a separate page.

How it works
------------
1. Every text line of the ORIGINAL file is read with its characters, fonts,
   colours and baseline. Pages are classified as one column or two columns,
   and section headings ("Experience", "Skills", ...) are located.
2. Each change is resolved to a concrete place: the exact lines a rewrite
   replaces, the entry a bullet belongs under, the line a skill is appended
   to, and so on.
3. The text of each column is treated as a "flow" of rows chained across
   pages. New text becomes blocks in that flow; the flow is laid out again,
   so content below an insertion moves down, onto the next page if needed
   (and onto a new page at the end of the document if needed).
4. Only pages that changed are rebuilt:
   - a static layer: the original page with the text of moved or replaced
     lines removed (narrow, baseline-only redactions so neighbouring lines
     are never touched) and graphics fully inside moved areas removed;
   - every moved group of rows drawn from a temporary copy of the original
     page in which all OTHER text was removed, so the page stays real,
     non-duplicated text for ATS parsers;
   - new text drawn with the line's own embedded font when it has the glyphs,
     otherwise the closest standard font, in the same size and colour.
   Unchanged pages are copied as they are.
5. The output is verified by re-extracting its words and comparing them with
   the expected words. A change that cannot be placed safely, or that fails
   verification, is reported as unplaced: the caller leaves it out of the
   document and tells the candidate. No new section is ever created.
"""

from __future__ import annotations

import io
import re
import statistics
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import fitz
import pypdf

from .section_mapper import SECTION_ALIASES
from .text_diff import narrow_edit, token_pattern, words_pattern

# Includes the private-use Symbol/Wingdings bullets Word exports and the
# replacement character some generators produce for an unmapped bullet.
BULLET_CHARS = set("•●▪■◦○◆◇►▸▶➢➤✓✔‣⁃-–—*·\uf0b7\uf0a7\uf076\uf0d8\ufffd")
DRAWABLE_BULLET = {
    "\uf0b7": "•",
    "\uf0a7": "▪",
    "\uf076": "•",
    "\uf0d8": "•",
    "\ufffd": "•",
}
SKILL_SEPARATORS = (" | ", " • ", " · ", " / ", ", ", "; ", ",", "|")
LIGATURES = {
    "ﬁ": "fi",
    "ﬂ": "fl",
    "ﬀ": "ff",
    "ﬃ": "ffi",
    "ﬄ": "ffl",
    "ﬅ": "st",
    "ﬆ": "st",
}
EXTRA_HEADINGS = {
    "summary": (
        "career summary",
        "professional profile",
        "about me",
        "career objective",
        "profile summary",
        "executive summary",
    ),
    "skills": (
        "key skills",
        "core skills",
        "skills and tools",
        "skills tools",
        "tools",
        "technical proficiencies",
        "skill set",
        "skillset",
        "expertise",
        "areas of expertise",
    ),
    "work_experience": (
        "work history",
        "career history",
        "employment",
        "professional background",
        "experience summary",
        "internships",
        "internship",
        "internship experience",
        "relevant experience",
        "freelance experience",
        "industry experience",
    ),
    "projects": ("academic projects", "key projects", "project experience", "project"),
    "education": (
        "academic qualifications",
        "educational qualifications",
        "qualifications",
        "academics",
        "education and training",
    ),
    "certifications": (
        "certifications and licenses",
        "certifications and trainings",
        "courses",
        "licenses and certifications",
        "training",
        "certification",
        "certifications and courses",
        "courses and certifications",
        "licenses",
    ),
}
_HEADING_KEYS = {
    re.sub(r"[^a-z]", "", alias): section
    for section, aliases in {
        key: tuple(SECTION_ALIASES.get(key, ())) + EXTRA_HEADINGS.get(key, ())
        for key in set(SECTION_ALIASES) | set(EXTRA_HEADINGS)
    }.items()
    for alias in aliases
}


class InplaceEditError(ValueError):
    """A change cannot be placed in the original PDF safely."""


# ---------------------------------------------------------------------------
# Document model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Style:
    font: str
    size: float
    color: tuple[float, float, float]
    bold: bool
    italic: bool
    serif: bool
    mono: bool
    page: int


@dataclass
class Char:
    c: str
    x0: float
    x1: float
    style: Style


@dataclass
class Line:
    id: int
    page: int
    x0: float
    y0: float
    x1: float
    y1: float
    baseline: float
    chars: list[Char]
    region: str = "C"
    section: str | None = None
    heading: str | None = None

    @property
    def text(self) -> str:
        return "".join(ch.c for ch in self.chars)

    @property
    def size(self) -> float:
        return max((ch.style.size for ch in self.chars), default=10.0)

    def dominant_style(self, start: int = 0, end: int | None = None) -> Style:
        counts: Counter[Style] = Counter(
            ch.style for ch in self.chars[start:end] if ch.c.strip()
        )
        if not counts:
            return self.chars[0].style
        return counts.most_common(1)[0][0]

    def text_start(self) -> int:
        """Index of the first character after a leading bullet and spaces."""
        index = 0
        while index < len(self.chars) and (
            self.chars[index].c in BULLET_CHARS or not self.chars[index].c.strip()
        ):
            index += 1
        return index if index < len(self.chars) else 0

    def has_text_bullet(self) -> bool:
        first = next((ch for ch in self.chars if ch.c.strip()), None)
        return bool(first and first.c in BULLET_CHARS)


@dataclass
class Run:
    text: str
    style: Style


@dataclass
class Block:
    """New text placed into a flow."""

    change_id: str
    runs: list[Run]
    x_start: float
    x_indent: float
    x_right: float
    pitch: float
    ascent: float
    descent: float
    # Bullet glyph copied from the source page: page, clip, baseline, the
    # line it belongs to (None for a vector bullet) and where its text starts.
    bullet_clip: tuple[int, fitz.Rect, float, int | None, float] | None = None
    # Graphics copied with the first line (a heading's rule): page, clip and
    # the baseline they were measured against.
    decorations: list[tuple[int, fitz.Rect, float]] = field(default_factory=list)
    share: Line | None = None
    gap_before: float = 0.0
    replaces: list[Line] = field(default_factory=list)
    space_width: float | None = None
    laid_out: list[list[tuple[float, str, Style]]] = field(default_factory=list)
    # An added line the candidate later removed: not placed or drawn.
    hidden: bool = False

    @property
    def text(self) -> str:
        return "".join(run.text for run in self.runs)

    def height(self) -> float:
        count = max(len(self.laid_out), 1)
        if self.share is not None:
            return (count - 1) * self.pitch
        return self.gap_before + count * self.pitch

    def first_baseline(self, top: float) -> float:
        """Baseline of a standalone block's first line, centred like a row."""
        return (
            top
            + self.gap_before
            + (self.pitch - self.ascent - self.descent) / 2
            + self.ascent
        )


@dataclass
class Row:
    page: int
    chain: str
    lines: list[Line]
    top: float
    bottom: float
    x0: float
    x1: float
    replaced: dict[int, Block] = field(default_factory=dict)
    appended: dict[int, Block] = field(default_factory=dict)
    removed: bool = False
    inserts: list[Block] = field(default_factory=list)

    @property
    def strip_height(self) -> float:
        return self.bottom - self.top

    def height(self) -> float:
        """Strip height plus the extra wrapped lines of in-row blocks."""
        extra = 0.0
        for block in [*self.replaced.values(), *self.appended.values()]:
            extra = max(extra, (max(len(block.laid_out), 1) - 1) * block.pitch)
        return self.strip_height + extra


@dataclass
class Placement:
    item: Row | Block
    page_slot: int
    top: float
    baseline: float | None = None


def _base_font(name: str) -> str:
    return re.sub(r"^[A-Z]{6}\+", "", str(name or "")).casefold()


def _style(span: dict[str, Any], page: int) -> Style:
    flags = int(span.get("flags") or 0)
    color = int(span.get("color") or 0)
    rgb = (((color >> 16) & 255) / 255, ((color >> 8) & 255) / 255, (color & 255) / 255)
    font = str(span.get("font") or "")
    lower = font.casefold()
    return Style(
        font=font,
        size=round(float(span.get("size") or 10.0), 2),
        color=rgb,
        bold=bool(flags & 16)
        or any(word in lower for word in ("bold", "black", "heavy", "semibold")),
        italic=bool(flags & 2) or "italic" in lower or "oblique" in lower,
        serif=bool(flags & 4),
        mono=bool(flags & 8),
        page=page,
    )


def _normalize_chars(chars: list[Char]) -> list[Char]:
    result = []
    for ch in chars:
        replacement = LIGATURES.get(ch.c)
        if replacement:
            width = (ch.x1 - ch.x0) / len(replacement)
            for index, letter in enumerate(replacement):
                result.append(
                    Char(
                        letter,
                        ch.x0 + index * width,
                        ch.x0 + (index + 1) * width,
                        ch.style,
                    )
                )
        else:
            result.append(ch)
    return result


def _split_on_gaps(chars: list[Char]) -> list[list[Char]]:
    """Split a visual line where a wide gap separates its parts (tabbed dates)."""
    segments: list[list[Char]] = [[]]
    last: Char | None = None
    for ch in chars:
        if (
            ch.c.strip()
            and last is not None
            and ch.x0 - last.x1 > 2.2 * max(last.style.size, 1.0)
        ):
            segments.append([])
        segments[-1].append(ch)
        if ch.c.strip():
            last = ch
    cleaned = []
    for segment in segments:
        while segment and not segment[-1].c.strip():
            segment.pop()
        while segment and not segment[0].c.strip():
            segment.pop(0)
        if segment:
            cleaned.append(segment)
    return cleaned


_PAGE_NUMBER = re.compile(r"^\s*(page\s*)?\d+(\s*(of|/)\s*\d+)?\s*$", re.IGNORECASE)


def heading_key(text: str) -> str:
    """One key for "Skills & Tools", "SKILLS AND TOOLS" and "Skills\xa0Tools"."""
    text = re.sub(r"\s*&\s*", " and ", text.replace("\xa0", " "))
    return re.sub(r"[^a-z]", "", text.casefold())


def _heading_section(text: str) -> str | None:
    key = heading_key(text)
    if not 3 <= len(key) <= 45:
        return None
    return _HEADING_KEYS.get(key)


_ICON_FONT = re.compile(r"dingbat|symbol|wingding|awesome|icon|material|glyph", re.I)


def heading_text(line: Line) -> str:
    """A line's text without an icon drawn in front of it ("✈ EXPERIENCE")."""
    chars = [ch for ch in line.chars]
    index = 0
    while index < len(chars) and not chars[index].c.strip():
        index += 1
    if index < len(chars):
        first = chars[index]
        rest = [ch for ch in chars[index + 1 :] if ch.c.strip()]
        lone = index + 1 < len(chars) and not chars[index + 1].c.strip()
        if rest and (
            _ICON_FONT.search(first.style.font)
            or (lone and first.style.font != rest[0].style.font)
        ):
            return "".join(ch.c for ch in chars[index + 1 :]).strip()
    return line.text


class PdfModel:
    """Read-only model of the source PDF: lines, regions, sections."""

    def __init__(self, doc: fitz.Document):
        self.doc = doc
        self.lines: list[Line] = []
        self.unsafe_pages: set[int] = set()
        self.splits: dict[int, float | None] = {}
        self.space_widths: dict[Style, float] = {}
        space_samples: dict[Style, list[float]] = {}
        for pno, page in enumerate(doc):
            if (
                page.rotation
                or abs(page.cropbox.x0) > 0.5
                or abs(page.cropbox.y0) > 0.5
            ):
                self.unsafe_pages.add(pno)
            raw = page.get_text("rawdict")
            for block in raw.get("blocks") or []:
                if block.get("type") != 0:
                    continue
                for raw_line in block.get("lines") or []:
                    direction = raw_line.get("dir") or (1, 0)
                    if abs(direction[1]) > 0.01:
                        continue
                    chars: list[Char] = []
                    baseline = None
                    for span in raw_line.get("spans") or []:
                        style = _style(span, pno)
                        if baseline is None:
                            baseline = float((span.get("origin") or (0, 0))[1])
                        for raw_char in span.get("chars") or []:
                            bbox = raw_char.get("bbox") or (0, 0, 0, 0)
                            char = Char(
                                raw_char.get("c") or "",
                                float(bbox[0]),
                                float(bbox[2]),
                                style,
                            )
                            if char.c == " " and char.x1 > char.x0:
                                space_samples.setdefault(style, []).append(
                                    char.x1 - char.x0
                                )
                            chars.append(char)
                    chars = _normalize_chars(chars)
                    y0, y1 = float(raw_line["bbox"][1]), float(raw_line["bbox"][3])
                    for segment in _split_on_gaps(chars):
                        self.lines.append(
                            Line(
                                id=len(self.lines),
                                page=pno,
                                x0=segment[0].x0,
                                y0=y0,
                                x1=segment[-1].x1,
                                y1=y1,
                                baseline=baseline if baseline is not None else y1,
                                chars=segment,
                            )
                        )
        self.space_widths = {
            style: statistics.median(samples)
            for style, samples in space_samples.items()
        }
        self._classify()
        self._assign_sections()
        bottoms = [line.y1 for line in self.lines if line.region != "S"]
        # The printable bottom: the lowest text in the document, or a bottom
        # margin mirroring the top margin when the pages are not full.
        top_margin = max(min((line.y0 for line in self.lines), default=36.0), 36.0)
        page_height = doc[0].rect.height if len(doc) else 842.0
        # Text drawn past the page edge is not a usable bottom.
        self.max_bottom = min(
            max(max(bottoms, default=0.0), page_height - top_margin),
            page_height - min(top_margin, 18.0),
        )
        tops = [line.y0 for line in self.lines if line.page > 0 and line.region != "S"]
        self.continuation_top = (
            min(tops) if tops else min((line.y0 for line in self.lines), default=72.0)
        )

    # -- geometry -------------------------------------------------------------

    def page_lines(self, pno: int) -> list[Line]:
        return [line for line in self.lines if line.page == pno]

    def _detect_split(self, pno: int) -> float | None:
        page = self.doc[pno]
        width = page.rect.width
        lines = [
            line for line in self.page_lines(pno) if line.y0 < page.rect.height * 0.95
        ]
        narrow = [line for line in lines if (line.x1 - line.x0) < 0.6 * width]
        best_score, best_xs = 0, []
        for percent in range(20, 81):
            x = width * percent / 100
            # Lines across x are allowed only above both columns (a name or
            # contact line over a sidebar layout): they are the header.
            crossing = [line for line in narrow if line.x0 < x < line.x1]
            band = max((line.y1 for line in crossing), default=-1.0)
            below = [line for line in narrow if line.y0 > band]
            left = [line for line in below if line.x1 <= x]
            right = [line for line in below if line.x0 >= x]
            if crossing and any(line.y0 < band for line in [*left, *right]):
                continue
            if len(left) < 3 or len(right) < 3:
                continue
            left_span = (min(ln.y0 for ln in left), max(ln.y1 for ln in left))
            right_span = (min(ln.y0 for ln in right), max(ln.y1 for ln in right))
            overlap = min(left_span[1], right_span[1]) - max(
                left_span[0], right_span[0]
            )
            if overlap < 0.3 * min(
                left_span[1] - left_span[0], right_span[1] - right_span[0]
            ):
                continue
            # Real columns have independent baselines; a right-aligned date
            # column shares its baselines with the text it belongs to.
            left_baselines = [ln.baseline for ln in left]
            shared = sum(
                1
                for r in right
                if any(abs(r.baseline - b) < 1.0 for b in left_baselines)
            )
            if shared > 0.5 * len(right):
                continue
            # A column has text of its own, not only dates or contact
            # details on the rows of the left side.
            left_shared = sum(
                1
                for ln in left
                if any(abs(ln.baseline - r.baseline) < 1.0 for r in right)
            )
            if len(right) - shared < 3 or len(left) - left_shared < 3:
                continue
            score = min(len(left), len(right))
            if score > best_score:
                best_score, best_xs = score, [x]
            elif score == best_score:
                best_xs.append(x)
        if not best_xs:
            return None
        # Put the boundary where no rule, underline or panel edge crosses it,
        # so graphics stay whole on one side.
        shapes = [
            fitz.Rect(d.get("rect"))
            for d in page.get_drawings()
            if fitz.Rect(d.get("rect")).width < 0.6 * width
        ]
        middle = statistics.median(best_xs)

        def crossings(x: float) -> int:
            return sum(1 for rect in shapes if rect.x0 + 0.5 < x < rect.x1 - 0.5)

        return min(best_xs, key=lambda x: (crossings(x), abs(x - middle)))

    def _classify(self) -> None:
        for pno, page in enumerate(self.doc):
            split = self._detect_split(pno)
            self.splits[pno] = split
            footer = self._footer_ids(pno, page.rect.height)
            for line in self.page_lines(pno):
                if line.id in footer:
                    line.region = "S"
                elif split is None:
                    line.region = "C"
                elif line.x1 <= split + 0.5:
                    line.region = "L"
                elif line.x0 >= split - 0.5:
                    line.region = "R"
                else:
                    line.region = "F"

    def _footer_ids(self, pno: int, height: float) -> set[int]:
        """Lines in the bottom band set apart from the body by a clear gap.

        Page numbers and running footers stay where they are; body text that
        merely runs low on the page is not a footer.
        """
        lines = sorted(self.page_lines(pno), key=lambda ln: ln.y0)
        if len(lines) < 2:
            return set()
        typical = statistics.median(ln.y1 - ln.y0 for ln in lines)
        body_size = statistics.median(ln.size for ln in lines)
        for index in range(1, len(lines)):
            line = lines[index]
            if line.y0 <= height * 0.9:
                continue
            gap = line.y0 - max(ln.y1 for ln in lines[:index])
            tail = lines[index:]
            looks_like_footer = all(
                ln.size < body_size * 0.95
                or _PAGE_NUMBER.search(ln.text)
                or self._repeats(ln)
                for ln in tail
            )
            if gap > 2 * typical or (gap > 0.25 * typical and looks_like_footer):
                return {ln.id for ln in tail}
        return set()

    def _repeats(self, line: Line) -> bool:
        """Same text (digits aside) near the same height on another page."""
        key = re.sub(r"\d+", "#", line.text.strip())
        return any(
            other.page != line.page
            and abs(other.y0 - line.y0) < 3
            and re.sub(r"\d+", "#", other.text.strip()) == key
            for other in self.lines
        )

    def reading_order(self) -> list[Line]:
        ordered: list[Line] = []
        for pno in range(len(self.doc)):
            lines = [line for line in self.page_lines(pno) if line.region != "S"]
            if self.splits.get(pno) is None:
                ordered.extend(sorted(lines, key=lambda ln: (round(ln.y0, 0), ln.x0)))
                continue
            column_top = min(
                (ln.y0 for ln in lines if ln.region in {"L", "R"}), default=0.0
            )
            header = [ln for ln in lines if ln.region == "F" and ln.y0 < column_top]
            rest = [ln for ln in lines if ln.region == "F" and ln.y0 >= column_top]
            for group in (
                header,
                [ln for ln in lines if ln.region == "L"],
                [ln for ln in lines if ln.region == "R"],
                rest,
            ):
                ordered.extend(sorted(group, key=lambda ln: (round(ln.y0, 0), ln.x0)))
        return ordered

    def _assign_sections(self) -> None:
        current: dict[str, str | None] = {}
        last_global: str | None = None
        for line in self.reading_order():
            key = line.region if line.region in {"L", "R"} else "C"
            section = _heading_section(heading_text(line))
            if section and self._shares_row(line):
                # "Tools:" before a list on its row is a label, not a heading.
                section = None
            if section:
                line.heading = section
                current[key] = section
                last_global = section
                line.section = section
                continue
            if key not in current:
                current[key] = last_global if key == "C" else None
            line.section = current[key]

    def _shares_row(self, line: Line) -> bool:
        return any(
            other.id != line.id
            and other.page == line.page
            and other.region == line.region
            and abs(other.baseline - line.baseline) < 1.6
            and other.text.strip()
            and _heading_section(heading_text(other)) is None
            for other in self.lines
        )

    def section_lines(self, section: str) -> list[Line]:
        return [
            ln
            for ln in self.reading_order()
            if ln.section == section and not ln.heading
        ]

    def heading_line(self, section: str) -> Line | None:
        return next((ln for ln in self.reading_order() if ln.heading == section), None)


# ---------------------------------------------------------------------------
# Change resolution
# ---------------------------------------------------------------------------


# A list separator next to a removed skill ("Python, Docker, SQL").
_REMOVE_SEPARATOR = r"[ \t]*(?:,|;|\||•|·|/)[ \t]*"


def _pattern(text: str) -> re.Pattern[str] | None:
    words = re.sub(
        r"^[\s" + re.escape("".join(BULLET_CHARS)) + r"]+", "", str(text or "")
    ).split()
    if not words:
        return None
    return re.compile(words_pattern(words), re.IGNORECASE)


def _token(text: str) -> re.Pattern[str] | None:
    """``text`` as one whole item of a skills line (see ``token_pattern``)."""
    words = str(text or "").split()
    return re.compile(token_pattern(words), re.IGNORECASE) if words else None


def _norm(text: str) -> str:
    return (
        re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(text or "")))
        .strip()
        .casefold()
    )


def _skill_label(line: Line) -> str | None:
    """The category of a "Databases: PostgreSQL, SQL" style skills line."""
    head, colon, _rest = line.text[line.text_start() :].partition(":")
    head = _norm(head)
    return head if colon and head and len(head) <= 40 else None


@dataclass
class _Op:
    kind: str
    change: dict[str, Any]
    lines: list[Line] = field(default_factory=list)
    start: int = 0
    end: int = 0
    anchor: Line | None = None
    style_line: Line | None = None
    block_target: str | None = None


# A new experience line goes after this many of the role's own bullets (or
# at the end of a shorter role), where a reader sees it without scrolling
# past the whole role.
DETAIL_AFTER_BULLETS = 2


class _Resolver:
    def __init__(
        self, model: PdfModel, bullet_of: Callable[[Line], bool] | None = None
    ):
        self.model = model
        self.bullet_of = bullet_of or (lambda line: line.has_text_bullet())
        self.used: set[int] = set()
        self.block_texts: dict[str, str] = {}

    def resolve(self, change: dict[str, Any]) -> _Op | list[_Op]:
        action = change.get("action")
        section = change.get("section")
        if action == "update_entry":
            action = "add_detail"
        if action in {"replace_text", "remove_text"}:
            return self._replace(change, section)
        if action in {"remove_item", "move_item"}:
            # Resolved against the outline once the page flows are built.
            if not change.get("item_key"):
                raise InplaceEditError("item change needs an item key")
            return _Op("item", change)
        if action == "add_skill":
            return self._skill(change)
        if action == "add_detail" and section in {"work_experience", "projects"}:
            return self._detail(change, section)
        if action == "add_detail" and section == "summary":
            lines = self.model.section_lines("summary")
            if not lines:
                raise InplaceEditError("summary not found in the document")
            return _Op("append", change, anchor=lines[-1])
        if action == "add_entry":
            return self._entry(change, section)
        raise InplaceEditError(f"unsupported change {action} on {section}")

    def _check_page(self, *lines: Line) -> None:
        for line in lines:
            if line.page in self.model.unsafe_pages:
                raise InplaceEditError("page layout cannot be edited safely")

    def _replace(self, change: dict[str, Any], section: str | None) -> _Op | list[_Op]:
        removal = change.get("action") == "remove_text"
        every = change.get("all_occurrences") is True
        pattern = _pattern(change.get("original_text") or "")
        if pattern is None:
            raise InplaceEditError("rewrite needs original text")
        for change_id, text in self.block_texts.items():
            if pattern.search(text):
                kind = "remove_block" if removal else "replace_block"
                return _Op(kind, change, block_target=change_id)
        skill_line = self._keyed_skill_line(change)
        if skill_line is not None:
            # The section view names the exact skills line of the token.
            token = _token(change.get("original_text") or "")
            # A wrapped skill ("Basic REST API" / "development") goes on to
            # the next line of the same column.
            order = self.model.reading_order()
            at = next(i for i, ln in enumerate(order) if ln.id == skill_line.id)
            lines = [skill_line]
            if at + 1 < len(order) and (
                order[at + 1].page == skill_line.page
                and order[at + 1].region == skill_line.region
                and not order[at + 1].heading
            ):
                lines.append(order[at + 1])
            matches = self._search(token, [skill_line])[:1] if token else []
            if token and not matches and len(lines) > 1:
                matches = self._search(token, lines)[:1]
            if not matches:
                raise InplaceEditError("skill was not found on its line")
            lines, start, end = matches[0]
            self._check_page(*lines)
            if any(line.id in self.used for line in lines):
                raise InplaceEditError("text was already changed")
            self.used.update(line.id for line in lines)
            kind = "remove" if removal else "replace"
            return _Op(kind, change, lines=lines, start=start, end=end)
        # "Everywhere" means the whole resume, not just the change's section.
        candidates = (
            self.model.section_lines(section)
            if section in _SECTIONS and not every
            else []
        )
        matches = self._search(pattern, candidates) if candidates else []
        if not matches:
            matches = self._search(pattern, self.model.reading_order())
        if not matches or (len(matches) != 1 and not every):
            raise InplaceEditError("text to rewrite was not found exactly once")
        ops = []
        for lines, start, end in matches:
            self._check_page(*lines)
            if len({line.page for line in lines}) > 1:
                raise InplaceEditError("rewrite spans a page break")
            for line in lines:
                if line.id in self.used:
                    raise InplaceEditError("text was already changed")
            self.used.update(line.id for line in lines)
            kind = "remove" if removal else "replace"
            ops.append(_Op(kind, change, lines=lines, start=start, end=end))
        return ops if every else ops[0]

    def _keyed_skill_line(self, change: dict[str, Any]) -> Line | None:
        """The line a section-view skill key ("skill:<line id>:<n>") names."""
        parts = str(change.get("item_key") or "").split(":")
        if len(parts) != 3 or parts[0] != "skill" or not parts[1].isdigit():
            return None
        line_id = int(parts[1])
        return next(
            (line for line in self.model.reading_order() if line.id == line_id),
            None,
        )

    def _search(
        self, pattern: re.Pattern[str], lines: list[Line]
    ) -> list[tuple[list[Line], int, int]]:
        # Group consecutive lines of the same page and column, then search
        # their joined text so a rewrite can span wrapped lines.
        groups: list[list[Line]] = []
        for line in lines:
            if line.id in self.used or line.heading:
                if groups and groups[-1]:
                    groups.append([])
                continue
            if (
                groups
                and groups[-1]
                and (
                    groups[-1][-1].page == line.page
                    and groups[-1][-1].region == line.region
                )
            ):
                groups[-1].append(line)
            else:
                groups.append([line])
        results = []
        for group in groups:
            if not group:
                continue
            joined, index = "", []
            for position, line in enumerate(group):
                if position:
                    joined += " "
                    index.append((position, -1))
                for char_index, ch in enumerate(line.chars):
                    joined += ch.c
                    index.append((position, char_index))
            for match in pattern.finditer(joined):
                first_line, first_char = index[match.start()]
                last_line, last_char = index[match.end() - 1]
                results.append(
                    (group[first_line : last_line + 1], first_char, last_char + 1)
                )
        return results

    def _skill(self, change: dict[str, Any]) -> _Op:
        lines = self.model.section_lines("skills")
        if not lines:
            # Never invent a second Skills section: the change is reported as
            # unplaced and the candidate is told instead.
            raise InplaceEditError("the resume has no skills section")
        category = change.get("target_entry_identifier") or self._skill_group(
            lines, str(change.get("content") or "")
        )
        last = self._skill_line(lines, category)
        self._check_page(last)
        if _skill_label(last) is not None:
            return _Op("append", change, anchor=last)
        if last.has_text_bullet() and not any(
            sep.strip() and sep.strip() in last.text[1:]
            for sep in SKILL_SEPARATORS
            if sep.strip() not in BULLET_CHARS
        ):
            return _Op("insert", change, anchor=last, style_line=last)
        if any(sep.strip() in last.text for sep in SKILL_SEPARATORS):
            return _Op("append", change, anchor=last)
        return _Op("insert", change, anchor=last, style_line=last)

    @staticmethod
    def _skill_group(lines: list[Line], skill: str) -> str | None:
        """The "Cloud: AWS, Docker" group a new skill belongs to, by name."""
        from app.resume_fix.skill_place import best_group

        groups: list[tuple[str, str]] = []
        for line in lines:
            label = _skill_label(line)
            if label is not None:
                groups.append((label, line.text.partition(":")[2]))
            elif groups:
                name, text = groups[-1]
                groups[-1] = (name, f"{text}, {line.text}")
        index = best_group(skill, groups)
        return groups[index][0] if index is not None else None

    @staticmethod
    def _skill_line(lines: list[Line], category: Any) -> Line:
        """The line a skill joins: the end of its category, else the last line.

        Categorised lists ("Databases: PostgreSQL, SQL") put a skill on the
        category the change names; a category that wraps continues on the
        following lines that carry no label of their own.
        """
        wanted = _norm(category or "").rstrip(":").strip()
        if wanted:
            for index, line in enumerate(lines):
                if _skill_label(line) != wanted:
                    continue
                end = index
                while (
                    end + 1 < len(lines)
                    and _skill_label(lines[end + 1]) is None
                    and not lines[end + 1].has_text_bullet()
                ):
                    end += 1
                return lines[end]
        return lines[-1]

    def _body_style(self, lines: list[Line]) -> Style | None:
        counts: Counter[Style] = Counter()
        for line in lines:
            for ch in line.chars:
                if ch.c.strip():
                    counts[ch.style] += 1
        return counts.most_common(1)[0][0] if counts else None

    def _detail(self, change: dict[str, Any], section: str) -> _Op:
        lines = self.model.section_lines(section)
        identifier = _norm(change.get("target_entry_identifier") or "")
        if not lines or not identifier:
            raise InplaceEditError("entry not found")
        hits = [i for i, line in enumerate(lines) if identifier in _norm(line.text)]
        if not hits:
            hits = [
                i
                for i, line in enumerate(lines)
                if len(_norm(line.text)) > 3 and _norm(line.text) in identifier
            ]
        if not hits:
            raise InplaceEditError("entry not found")
        start = hits[0]
        body = self._body_style(lines)

        def is_body(line: Line) -> bool:
            return line.has_text_bullet() or line.dominant_style() == body

        index = start
        # Remaining header lines of this entry (title, dates, location).
        while (
            index + 1 < len(lines)
            and not is_body(lines[index + 1])
            and index - start < 3
        ):
            index += 1
        anchor = lines[index]
        while index + 1 < len(lines) and is_body(lines[index + 1]):
            index += 1
            anchor = lines[index]
        # Lines before the first bullet (dates, location) stay above it.
        starts = [i for i in range(start + 1, index + 1) if self.bullet_of(lines[i])]
        if len(starts) > DETAIL_AFTER_BULLETS:
            # Right after the role's second bullet (and its wrapped lines).
            anchor = lines[starts[DETAIL_AFTER_BULLETS] - 1]
        bodies = [line for line in lines[start : index + 1] if is_body(line)]
        style_line = next(
            (ln for ln in reversed(bodies) if ln.has_text_bullet()), None
        ) or (bodies[-1] if bodies else anchor)
        self._check_page(anchor)
        return _Op("insert", change, anchor=anchor, style_line=style_line)

    def _entry(self, change: dict[str, Any], section: str | None) -> _Op:
        lines = self.model.section_lines(section) if section else []
        if not lines:
            raise InplaceEditError(f"the resume has no {section} section")
        bulleted = [line for line in lines if line.has_text_bullet()]
        style_line = bulleted[-1] if len(bulleted) * 2 >= len(lines) else lines[0]
        self._check_page(lines[-1])
        return _Op("insert", change, anchor=lines[-1], style_line=style_line)


_SECTIONS = {
    "summary",
    "skills",
    "work_experience",
    "projects",
    "education",
    "certifications",
}


# ---------------------------------------------------------------------------
# Fonts
# ---------------------------------------------------------------------------


@dataclass
class _Font:
    font: fitz.Font
    buffer: bytes | None
    name: str


class FontBook:
    """Reuse the line's own embedded font, or the closest standard font."""

    _BASE14 = {
        "sans": ("helv", "hebo", "heit", "hebi"),
        "serif": ("tiro", "tibo", "tiit", "tibi"),
        "mono": ("cour", "cobo", "coit", "cobi"),
    }

    def __init__(self, doc: fitz.Document):
        self.doc = doc
        self._fonts: dict[int, list[tuple]] = {}
        self._embedded: dict[tuple[int, str], _Font | None] = {}
        self._standard: dict[str, fitz.Font] = {}

    def _family(self, style: Style) -> str:
        lower = style.font.casefold()
        if style.mono or "courier" in lower or "mono" in lower:
            return "mono"
        if "sans" not in lower and (
            style.serif
            or any(
                name in lower
                for name in (
                    "times",
                    "georgia",
                    "garamond",
                    "cambria",
                    "palatino",
                    "book",
                    "serif",
                )
            )
        ):
            return "serif"
        return "sans"

    def _standard_name(self, style: Style) -> str:
        names = self._BASE14[self._family(style)]
        return names[(1 if style.bold else 0) + (2 if style.italic else 0)]

    def _embedded_font(self, style: Style) -> _Font | None:
        key = (style.page, _base_font(style.font))
        if key in self._embedded:
            return self._embedded[key]
        found = None
        fonts = self._fonts.setdefault(
            style.page, self.doc[style.page].get_fonts(full=True)
        )
        for entry in fonts:
            xref, basefont = entry[0], entry[3]
            if _base_font(basefont) != key[1]:
                continue
            try:
                _name, ext, _subtype, buffer = self.doc.extract_font(xref)
                if buffer and ext not in ("n/a", ""):
                    found = _Font(fitz.Font(fontbuffer=buffer), buffer, f"E{xref}")
            except Exception:  # noqa: BLE001 - unreadable font program: use a standard font
                found = None
            break
        self._embedded[key] = found
        return found

    def resolve(self, style: Style, text: str) -> _Font:
        needed = {ord(ch) for ch in text if ch.strip()}
        embedded = self._embedded_font(style)
        if embedded and all(embedded.font.has_glyph(code) for code in needed):
            return embedded
        name = self._standard_name(style)
        font = self._standard.setdefault(name, fitz.Font(name))
        if all(font.has_glyph(code) for code in needed):
            return _Font(font, None, name)
        raise InplaceEditError("no available font can draw this text")


# ---------------------------------------------------------------------------
# Editor
# ---------------------------------------------------------------------------


# Page index, rectangle and change id of every added or rewritten line.
Highlight = tuple[int, tuple[float, float, float, float], str]


@dataclass
class InplaceResult:
    pdf: bytes
    applied_ids: list[str]
    fallback_ids: list[str]
    highlights: list[Highlight]


class _Composer:
    """Builds the editable flows, applies resolved operations and lays out."""

    def __init__(self, source: bytes, model_doc: fitz.Document, modes: dict[int, str]):
        self.source = source
        self.doc = model_doc
        self.model = PdfModel(model_doc)
        self.modes = modes
        self.fonts = FontBook(model_doc)
        self.blocks: dict[str, Block] = {}
        self.all_blocks: list[Block] = []
        self.rows: dict[tuple[int, str], list[Row]] = {}
        self.added_text: list[str] = []
        self.removed_text: list[str] = []
        self._drawing_cache: dict[int, list[dict[str, Any]]] = {}
        self._outline: Any = None

    def outline(self) -> Any:
        """Sections, entries and bullets of this document (built once)."""
        if self._outline is None:
            from .pdf_outline import OutlineState

            self._outline = OutlineState(self)
        return self._outline

    # -- flows -----------------------------------------------------------------

    def _columns(self, pno: int) -> bool:
        return self.model.splits.get(pno) is not None and self.modes.get(pno) != "rows"

    def _chain_key(self, line: Line) -> str:
        if self._columns(line.page) and line.region in {"L", "R"}:
            return line.region
        return "C"

    def _chain_bounds(self, pno: int, chain: str) -> tuple[float, float]:
        width = self.doc[pno].rect.width
        split = self.model.splits.get(pno)
        if chain == "L" and split is not None:
            return 0.0, split
        if chain == "R" and split is not None:
            return split, width
        return 0.0, width

    def build_rows(self) -> None:
        for pno in range(len(self.doc)):
            chains = ("L", "R", "C") if self._columns(pno) else ("C",)
            for chain in chains:
                lines = sorted(
                    (
                        line
                        for line in self.model.page_lines(pno)
                        if line.region != "S" and self._chain_key(line) == chain
                    ),
                    key=lambda ln: (ln.y0, ln.x0),
                )
                groups: list[list[Line]] = []
                for line in lines:
                    if groups:
                        bottom = max(ln.y1 for ln in groups[-1])
                        top = min(ln.y0 for ln in groups[-1])
                        overlap = min(bottom, line.y1) - max(top, line.y0)
                        smallest = min(bottom - top, line.y1 - line.y0)
                        if overlap > 0.5 * smallest:
                            groups[-1].append(line)
                            continue
                    groups.append([line])
                x0, x1 = self._chain_bounds(pno, chain)
                raw = [(min(ln.y0 for ln in g), max(ln.y1 for ln in g)) for g in groups]
                rows = []
                for index, group in enumerate(groups):
                    top = (
                        raw[index][0] - 1.0
                        if index == 0
                        else (raw[index - 1][1] + raw[index][0]) / 2
                    )
                    bottom = (
                        raw[index][1] + 1.0
                        if index == len(groups) - 1
                        else (raw[index][1] + raw[index + 1][0]) / 2
                    )
                    rows.append(Row(pno, chain, group, top, bottom, x0, x1))
                self.rows[(pno, chain)] = rows

    def _row_of(self, line: Line) -> Row:
        for row in self.rows.get((line.page, self._chain_key(line)), []):
            if any(member.id == line.id for member in row.lines):
                return row
        raise InplaceEditError("line is not part of an editable flow")

    def _pitch(self, line: Line) -> float:
        lines = sorted(
            (ln for ln in self.model.page_lines(line.page) if ln.region == line.region),
            key=lambda ln: ln.baseline,
        )
        gaps = []
        for upper, lower in zip(lines, lines[1:], strict=False):
            gap = lower.baseline - upper.baseline
            if (
                abs(upper.size - line.size) < 0.6
                and abs(lower.size - line.size) < 0.6
                and 0.9 * line.size < gap < 2.0 * line.size
            ):
                gaps.append(gap)
        return statistics.median(gaps) if gaps else round(line.size * 1.25, 2)

    def _x_right(self, line: Line, row: Row) -> float:
        same = [
            other.x1
            for other in self.model.page_lines(line.page)
            if other.region == line.region and not other.heading
        ]
        rules = [
            clip.x1 - 1.0
            for other in self.model.page_lines(line.page)
            if other.heading and other.region == line.region
            for _page, clip, _baseline in self._heading_rules(other)
        ]
        right = max([line.x1, *same, *rules])
        split = self.model.splits.get(line.page)
        if line.region == "L" and split is not None:
            right = min(right, split - 2.0)
        right = min(right, row.x1 - 1.0)
        for other in row.lines:
            if other.id != line.id and other.x0 > line.x1:
                right = min(right, other.x0 - 0.6 * line.size)
        return max(right, line.x1)

    def starts_bullet(self, line: Line) -> bool:
        """A line that begins a bullet: a text bullet or a small drawn mark
        just left of its text (needs no rows, so changes can use it)."""
        if line.has_text_bullet():
            return True
        if not line.chars:
            return False
        start = line.chars[line.text_start()].x0
        area = fitz.Rect(start - 20, line.y0 - 1, start - 0.5, line.y1 + 1)
        # A bullet mark is small next to its text; a bigger dot is a
        # timeline marker or an icon, not a bullet.
        limit = 0.6 * line.size
        return any(
            fitz.Rect(d.get("rect")).width <= limit
            and fitz.Rect(d.get("rect")).height <= limit
            and area.contains(fitz.Rect(d.get("rect")))
            for d in self._drawings(line.page)
        )

    def _bullet_for(
        self, line: Line
    ) -> tuple[int, fitz.Rect, float, int | None, float] | None:
        start = line.chars[line.text_start()].x0 if line.chars else line.x0
        if line.has_text_bullet():
            first = next(ch for ch in line.chars if ch.c.strip())
            clip = fitz.Rect(first.x0 - 0.5, line.y0, start - 0.3, line.y1)
            return (line.page, clip, line.baseline, line.id, start)
        row = self._row_of(line)
        area = fitz.Rect(row.x0, line.y0 - 1, start - 0.5, line.y1 + 1)
        if area.width > 1:
            for drawing in self.doc[line.page].get_drawings():
                rect = fitz.Rect(drawing.get("rect"))
                if rect.width < 12 and rect.height < 12 and area.contains(rect):
                    clip = fitz.Rect(rect.x0 - 0.5, line.y0, rect.x1 + 0.5, line.y1)
                    return (line.page, clip, line.baseline, None, start)
        return None

    def _space(self, style: Style) -> float:
        return self.model.space_widths.get(style) or 0.27 * style.size

    def _new_block(
        self, change_id: str, runs: list[Run], line: Line, *, bullet: bool
    ) -> Block:
        row = self._row_of(line)
        x_text = line.chars[line.text_start()].x0 if line.chars else line.x0
        block = Block(
            change_id=change_id,
            runs=runs,
            x_start=x_text,
            x_indent=x_text,
            x_right=self._x_right(line, row),
            pitch=self._pitch(line),
            ascent=line.baseline - line.y0,
            descent=line.y1 - line.baseline,
        )
        block.space_width = self._space(runs[0].style)
        if bullet:
            block.bullet_clip = self._bullet_for(line)
        self.all_blocks.append(block)
        return block

    def _apply_item(self, change: dict[str, Any]) -> None:
        """Remove or move a whole section, entry or bullet of the outline."""
        state = self.outline()
        item = state.by_key.get(str(change.get("item_key") or ""))
        if item is None or item.key in state.removed or item.kind == "skill":
            raise InplaceEditError("that part of the resume was not found")
        if change.get("action") == "move_item":
            if not state.move(item, str(change.get("direction") or "")):
                raise InplaceEditError("that part cannot be moved there safely")
            return
        rows = state.remove(item)
        if not rows:
            raise InplaceEditError("that part cannot be removed safely")
        for row in rows:
            row.removed = True
        self.removed_text.extend(line.text for line in item.lines)

    def _remove_whole_lines(self, op: _Op) -> bool:
        """Drop the rows of a removed line (a bullet, a one-line entry).

        Only when the removal covers each line's whole text and every row
        holds just that line; the flow below then moves up.
        """
        first, last = op.lines[0], op.lines[-1]
        before = "".join(ch.c for ch in first.chars[first.text_start() : op.start])
        after = "".join(ch.c for ch in last.chars[op.end :])
        if before.strip() or after.strip(" .;,"):
            return False
        rows = [self._row_of(line) for line in op.lines]
        if any(len(row.lines) != 1 for row in rows):
            return False
        for row in rows:
            row.removed = True
        self.removed_text.extend(line.text for line in op.lines)
        return True

    @staticmethod
    def _widen_to_separator(op: _Op) -> None:
        """Take one neighbouring list separator with a removed skill/phrase."""
        first, last = op.lines[0], op.lines[-1]
        tail = "".join(ch.c for ch in last.chars[op.end :])
        following = re.match(_REMOVE_SEPARATOR, tail)
        if following:
            op.end += following.end()
            return
        head = "".join(ch.c for ch in first.chars[: op.start])
        preceding = re.search(_REMOVE_SEPARATOR + r"$", head)
        if preceding and preceding.start() > first.text_start():
            op.start = preceding.start()

    def apply(self, op: _Op) -> None:
        change = op.change
        change_id = str(change.get("change_id"))
        content = re.sub(r"\s+", " ", str(change.get("content") or "")).strip()
        if op.kind == "item":
            self._apply_item(change)
            return
        if op.kind == "remove":
            if self._remove_whole_lines(op):
                return
            self._widen_to_separator(op)
            op.kind, content = "replace", ""
        if op.kind == "remove_block":
            block = self.blocks[op.block_target]
            pattern = _pattern(change.get("original_text") or "")
            match = pattern.search(block.text) if pattern else None
            if not match:
                raise InplaceEditError("text to remove was not found")
            text = block.text
            start, end = match.start(), match.end()
            following = re.match(_REMOVE_SEPARATOR, text[end:])
            preceding = re.search(_REMOVE_SEPARATOR + r"$", text[:start])
            if following:
                end += following.end()
            elif preceding:
                start = preceding.start()
            self.removed_text.append(text[start:end])
            remaining = (text[:start] + text[end:]).strip()
            if not remaining and block.share is None and not block.replaces:
                block.hidden = True
            block.runs = [Run(remaining, block.runs[0].style)]
            self.blocks[change_id] = block
            return
        if op.kind == "replace_block":
            block = self.blocks[op.block_target]
            pattern = _pattern(change.get("original_text") or "")
            text = block.text
            match = pattern.search(text) if pattern else None
            if not match:
                raise InplaceEditError("text to rewrite was not found")
            self.removed_text.append(match.group())
            self.added_text.append(content)
            block.runs = [
                Run(
                    text[: match.start()] + content + text[match.end() :],
                    block.runs[0].style,
                )
            ]
            self.blocks[change_id] = block
            return
        if op.kind == "replace" and content and len(op.lines) == 1:
            # Rewrite only the words that change; the rest of the line keeps
            # its own glyphs untouched.
            line_text = "".join(ch.c for ch in op.lines[0].chars)
            op.start, op.end, content = narrow_edit(
                line_text, op.start, op.end, content
            )
        if op.kind == "replace":
            first, last = op.lines[0], op.lines[-1]
            rows = [self._row_of(line) for line in op.lines]
            for _line, row in zip(op.lines[1:], rows[1:], strict=True):
                if len(row.lines) > 1:
                    raise InplaceEditError(
                        "wrapped text shares its row with other text"
                    )
            style = first.dominant_style(
                op.start, op.end if len(op.lines) == 1 else None
            )
            runs = [Run(content, style)]
            for ch in last.chars[op.end :]:
                if runs[-1].style == ch.style:
                    runs[-1] = Run(runs[-1].text + ch.c, ch.style)
                else:
                    runs.append(Run(ch.c, ch.style))
            removed = "".join(ch.c for ch in first.chars[op.start :])
            for line in op.lines[1:]:
                removed += " " + line.text
            block = self._new_block(change_id, runs, first, bullet=False)
            block.x_start = (
                first.chars[op.start].x0 if op.start < len(first.chars) else first.x0
            )
            if len(op.lines) > 1:
                second = op.lines[1]
                block.x_indent = second.chars[second.text_start()].x0
                block.pitch = second.baseline - first.baseline
            block.replaces = list(op.lines)
            rows[0].replaced[first.id] = block
            for row in rows[1:]:
                row.removed = True
            self.removed_text.append(removed)
            self.added_text.append("".join(run.text for run in runs))
            self.blocks[change_id] = block
            return
        if op.kind == "append":
            line = op.anchor
            if change.get("action") == "add_skill":
                body = line.text[line.text_start() :]
                separator = next((sep for sep in SKILL_SEPARATORS if sep in body), ", ")
                if not separator.endswith(" "):
                    separator += " "
                text = separator + content
                style = next(ch.style for ch in reversed(line.chars) if ch.c.strip())
            else:
                text = " " + content
                style = line.dominant_style()
            row = self._row_of(line)
            existing = row.appended.get(line.id)
            if existing is not None:
                # Several skills joining the same line share one block, so a
                # later one never replaces an earlier one (which used to fail
                # verification and push it onto a continuation page).
                existing.runs.append(Run(text, style))
                self.added_text.append(text)
                self.blocks[change_id] = existing
                return
            block = self._new_block(change_id, [Run(text, style)], line, bullet=False)
            block.share = line
            self._row_of(line).appended[line.id] = block
            self.added_text.append(text)
            self.blocks[change_id] = block
            return
        if op.kind == "insert":
            style_line = op.style_line or op.anchor
            style = style_line.dominant_style(style_line.text_start())
            block = self._new_block(
                change_id, [Run(content, style)], style_line, bullet=True
            )
            self._row_of(op.anchor).inserts.append(block)
            if block.bullet_clip and block.bullet_clip[3] is not None:
                line = next(
                    ln for ln in self.model.lines if ln.id == block.bullet_clip[3]
                )
                self.added_text.append(line.text[: line.text_start()])
            self.added_text.append(content)
            self.blocks[change_id] = block
            return
        raise InplaceEditError(f"unsupported operation {op.kind}")

    def join_line_edits(self) -> None:
        """One line both rewritten (a skill removed) and appended to (a skill
        added): the added text continues the rewritten line instead of
        starting where the original line ended, which left a gap.
        """
        for rows in self.rows.values():
            for row in rows:
                for line_id in [i for i in row.appended if i in row.replaced]:
                    rewritten = row.replaced[line_id]
                    added = row.appended.pop(line_id)
                    rewritten.runs.extend(added.runs)
                    self.all_blocks = [b for b in self.all_blocks if b is not added]
                    for change_id, block in list(self.blocks.items()):
                        if block is added:
                            self.blocks[change_id] = rewritten

    def _drawings(self, pno: int) -> list[dict[str, Any]]:
        if pno not in self._drawing_cache:
            self._drawing_cache[pno] = self.doc[pno].get_drawings()
        return self._drawing_cache[pno]

    def _heading_rules(self, heading: Line) -> list[tuple[int, fitz.Rect, float]]:
        """Thin rules drawn just under (or over) a heading, to repeat them."""
        rules = []
        for drawing in self._drawings(heading.page):
            rect = fitz.Rect(drawing.get("rect"))
            if rect.height > 2.5 or rect.width < heading.x1 - heading.x0:
                continue
            near = (
                heading.y0 - 0.6 * heading.size
                <= rect.y0
                <= heading.baseline + heading.size
            )
            if near and rect.x0 <= heading.x0 + 2 and rect.x1 > heading.x0:
                width = max(drawing.get("width") or 1.0, 1.0)
                clip = fitz.Rect(
                    rect.x0 - width, rect.y0 - width, rect.x1 + width, rect.y1 + width
                )
                rules.append((heading.page, clip, heading.baseline))
        return rules

    # -- layout ------------------------------------------------------------------

    def _wrap(self, block: Block) -> None:
        lines: list[list[tuple[float, str, Style]]] = [[]]
        x = block.x_start
        if block.share is not None:
            last = next(
                (ch for ch in reversed(block.share.chars) if ch.c.strip()), None
            )
            x = last.x1 if last else block.share.x1
        for run in block.runs:
            for token in re.findall(r"\S+|\s+", run.text):
                if token.isspace():
                    if lines[-1] or (block.share is not None and len(lines) == 1):
                        x += (block.space_width or self._space(run.style)) * len(token)
                    continue
                width = self.fonts.resolve(run.style, token).font.text_length(
                    token, fontsize=run.style.size
                )
                if x + width > block.x_right + 0.5 and (
                    lines[-1] or block.share is not None
                ):
                    lines.append([])
                    x = block.x_indent
                    if x + width > block.x_right + 0.5:
                        raise InplaceEditError("a word is wider than the column")
                lines[-1].append((x, token, run.style))
                x += width
        if block.share is None and not lines[0]:
            lines.pop(0)
        block.laid_out = lines or [[]]

    def _items(self, pno: int, chain: str) -> list[Row | Block]:
        items: list[Row | Block] = []
        rows = self.rows.get((pno, chain), [])
        if self._outline is not None:
            # Rows in the order the candidate arranged them (moves).
            rows = self._outline.order.get((pno, chain), rows)
        for row in rows:
            items.append(row)
            items.extend(row.inserts)
        return items

    def layout(self) -> tuple[list[tuple[str, int]], list[Placement]]:
        for block in self.all_blocks:
            self._wrap(block)
        affected = {
            (row.page, row.chain)
            for rows in self.rows.values()
            for row in rows
            if row.replaced or row.appended or row.removed or row.inserts
        }
        if self._outline is not None:
            affected |= {
                key
                for key, order in self._outline.order.items()
                if any(
                    a is not b
                    for a, b in zip(order, self.rows.get(key, []), strict=False)
                )
            }
        # Every chain of an edited page is laid out (most in place), so the
        # rebuilt page can be written in reading order.
        affected_pages = {page for page, _chain in affected}
        page_count = len(self.doc)
        slots: list[tuple[str, int]] = [("page", pno) for pno in range(page_count)]
        placements: list[Placement] = []
        bottom = self.model.max_bottom + 0.5
        carry: dict[str, list[Row | Block]] = {}
        index = 0
        while index < len(slots):
            kind, pno = slots[index]
            page_chains = (
                [chain for (page, chain) in self.rows if page == pno]
                if kind == "page"
                else []
            )
            next_carry: dict[str, list[Row | Block]] = {}
            for chain in dict.fromkeys([*page_chains, *carry]):
                incoming = carry.pop(chain, [])
                own = self._items(pno, chain) if chain in page_chains else []
                if not incoming and pno not in affected_pages:
                    continue
                own_rows = [item for item in own if isinstance(item, Row)]
                cursor = (
                    min(row.top for row in own_rows)
                    if own_rows
                    else self.model.continuation_top - 1.0
                )
                if incoming:
                    cursor = min(cursor, self.model.continuation_top - 1.0)
                first = True
                last_baseline: float | None = None
                queue = incoming + own
                previous_row: Row | None = None
                for position, item in enumerate(queue):
                    if isinstance(item, Row) and item.removed:
                        # A removed line takes away its own line spacing
                        # only: the larger gap that followed it (before the
                        # next entry or heading) stays as it was.
                        if previous_row is not None and previous_row.page == item.page:
                            pitch = max(ln.baseline for ln in item.lines) - max(
                                ln.baseline for ln in previous_row.lines
                            )
                            if 0 < pitch < item.strip_height:
                                cursor += item.strip_height - pitch
                        previous_row = item
                        continue
                    if isinstance(item, Row):
                        previous_row = item
                    if isinstance(item, Block) and item.hidden:
                        continue
                    height = item.height()
                    if cursor + height > bottom and not first:
                        next_carry[chain] = queue[position:]
                        break
                    placement = Placement(item, index, cursor)
                    if isinstance(item, Row):
                        dy = cursor - item.top
                        lowest = max(item.lines, key=lambda ln: ln.baseline)
                        extra = height - item.strip_height
                        last_baseline = lowest.baseline + dy + extra
                    else:
                        # A new line follows the line above it at the normal
                        # line spacing; the gap below it is kept as it was.
                        if last_baseline is None:
                            placement.baseline = item.first_baseline(cursor)
                        else:
                            placement.baseline = (
                                last_baseline + item.gap_before + item.pitch
                            )
                        last_baseline = (
                            placement.baseline
                            + (max(len(item.laid_out), 1) - 1) * item.pitch
                        )
                    placements.append(placement)
                    cursor += height
                    first = False
            carry = next_carry
            if carry:
                upcoming = slots[index + 1] if index + 1 < len(slots) else None
                compatible = (
                    upcoming is not None
                    and upcoming[0] == "page"
                    and set(carry)
                    <= {chain for (page, chain) in self.rows if page == upcoming[1]}
                )
                if not compatible:
                    slots.insert(index + 1, ("new", pno))
            index += 1
            if len(slots) > page_count + 8:
                raise InplaceEditError("changes do not fit")
        return slots, placements


def _words(text: str) -> Counter[str]:
    return Counter(
        re.findall(r"[0-9a-z]+", unicodedata.normalize("NFKC", text).casefold())
    )


def _thin(line: Line, x0: float | None = None) -> fitz.Rect:
    """Baseline band of a line: redacting it never touches neighbouring lines.

    From ``x0`` (a rewrite that starts mid-line) the band starts just inside
    that character: glyph boxes overlap, so starting before it would also
    take the end of the word kept in front ("Git" of "Git, Docker").
    """
    start = line.x0 - 0.4 if x0 is None else x0 + 0.4
    return fitz.Rect(
        start,
        line.baseline - 0.35 * line.size,
        line.x1 + 0.4,
        line.baseline - 0.05 * line.size,
    )


def _excluded(row: Row) -> list[tuple[Line, float]]:
    result = []
    for line_id, block in row.replaced.items():
        line = next(ln for ln in row.lines if ln.id == line_id)
        result.append((line, block.x_start))
    return result


def _redact(page: fitz.Page, rects: list[fitz.Rect], **options: int) -> None:
    for rect in rects:
        page.add_redact_annot(rect, fill=False)
    page.apply_redactions(**options)


_TEXT_ONLY = {
    "images": fitz.PDF_REDACT_IMAGE_NONE,
    "graphics": fitz.PDF_REDACT_LINE_ART_NONE,
    "text": fitz.PDF_REDACT_TEXT_REMOVE,
}


def _page_font(page: fitz.Page, slot: int, font: _Font) -> str:
    """Register ``font`` in the page's own /Resources/Font; return its name.

    PyMuPDF's ``insert_font`` counts fonts inside the page's form XObjects
    (the copied original) as already present and then skips adding them to
    the page itself. MuPDF still renders that text, but stricter parsers
    (pypdf, ATS) cannot decode it. This happens whenever the source already
    uses the name, e.g. a resume that is itself an earlier edited copy.
    """
    doc = page.parent
    used = {entry[4] for entry in page.get_fonts(full=True)}
    if font.buffer is not None:
        name, suffix = f"{font.name}P{slot}", 0
        while name in used:
            suffix += 1
            name = f"{font.name}P{slot}V{suffix}"
        page.insert_font(fontname=name, fontbuffer=font.buffer)
        return name
    name = font.name
    xref = page.insert_font(fontname=name)
    # xref_set_key cannot follow indirect objects: walk to the font dictionary.
    target, path = page.xref, "Resources"
    for key in ("Font", name):
        kind, value = doc.xref_get_key(target, path)
        if kind == "xref":
            target, path = int(value.split()[0]), key
        else:
            path = f"{path}/{key}"
    if doc.xref_get_key(target, path)[0] == "null":
        doc.xref_set_key(target, path, f"{xref} 0 R")
    return name


def _render(
    composer: _Composer,
    slots: list[tuple[str, int]],
    placements: list[Placement],
    highlight: bool,
) -> tuple[bytes, list[Highlight]]:
    src = fitz.open(stream=composer.source, filetype="pdf")
    static = fitz.open(stream=composer.source, filetype="pdf")
    out = fitz.open()
    highlights: list[Highlight] = []
    slot_of_page = {
        pno: index for index, (kind, pno) in enumerate(slots) if kind == "page"
    }

    moved: dict[int, list[tuple[Row, int, float]]] = {}
    for placement in placements:
        if isinstance(placement.item, Row):
            row = placement.item
            dy = placement.top - row.top
            if slot_of_page.get(row.page) != placement.page_slot or abs(dy) > 0.05:
                moved.setdefault(row.page, []).append((row, placement.page_slot, dy))
    changed_pages = set(moved)
    for rows in composer.rows.values():
        for row in rows:
            if row.replaced or row.appended or row.removed or row.inserts:
                changed_pages.add(row.page)
    rebuilt = {slot_of_page[pno] for pno in changed_pages}
    rebuilt |= {
        placement.page_slot
        for placement in placements
        if not isinstance(placement.item, Row)
    }
    rebuilt |= {slot for _row_list in moved.values() for _row, slot, _dy in _row_list}
    rebuilt |= {index for index, (kind, _pno) in enumerate(slots) if kind == "new"}
    # Rows laid out where they already are, on a page being rebuilt: their
    # text is redrawn in reading order with the new lines (graphics stay).
    stationary: set[int] = set()
    for placement in placements:
        item = placement.item
        if isinstance(item, Row) and placement.page_slot in rebuilt:
            if id(item) not in {id(r) for r, _s, _d in moved.get(item.page, [])}:
                stationary.add(id(item))
                changed_pages.add(item.page)

    # Static layer of every rebuilt original page.
    for pno in changed_pages:
        page = static[pno]
        moved_ids = {id(row) for row, _slot, _dy in moved.get(pno, [])}
        text_rects: list[fitz.Rect] = []
        graphic_rects: list[fitz.Rect] = []
        for rows in composer.rows.values():
            for row in rows:
                if row.page != pno:
                    continue
                if id(row) in moved_ids or row.removed:
                    text_rects.extend(_thin(line) for line in row.lines)
                    graphic_rects.append(fitz.Rect(row.x0, row.top, row.x1, row.bottom))
                elif id(row) in stationary:
                    text_rects.extend(_thin(line) for line in row.lines)
                else:
                    text_rects.extend(
                        _thin(line, start) for line, start in _excluded(row)
                    )
        if text_rects:
            _redact(page, text_rects, **_TEXT_ONLY)
        if graphic_rects:
            union = fitz.Rect(graphic_rects[0])
            for rect in graphic_rects[1:]:
                union |= rect
            inside = partial = big = 0
            for info in page.get_image_info():
                bbox = fitz.Rect(info["bbox"])
                if not bbox.intersects(union):
                    continue
                if union.contains(bbox):
                    inside += 1
                elif bbox.get_area() > 0.4 * page.rect.get_area():
                    big += 1
                else:
                    partial += 1
            if partial or (inside and big):
                raise InplaceEditError("an image overlaps the content that has to move")
            _redact(
                page,
                graphic_rects,
                images=fitz.PDF_REDACT_IMAGE_REMOVE
                if inside
                else fitz.PDF_REDACT_IMAGE_NONE,
                graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
                text=fitz.PDF_REDACT_TEXT_NONE,
            )

    for slot, (kind, pno) in enumerate(slots):
        if kind == "page" and slot not in rebuilt:
            out.insert_pdf(src, from_page=pno, to_page=pno)
            continue
        template = src[pno]
        page = out.new_page(width=template.rect.width, height=template.rect.height)
        if kind == "page":
            page.show_pdf_page(page.rect, static, pno)
            moved_rects = [
                fitz.Rect(r.x0, r.top, r.x1, r.bottom)
                for r, _s, _d in moved.get(pno, [])
            ]
            for link in template.get_links():
                rect = fitz.Rect(link["from"])
                centre = (rect.tl + rect.br) / 2
                if link.get("kind") == fitz.LINK_URI and not any(
                    m.contains(centre) for m in moved_rects
                ):
                    page.insert_link(
                        {"kind": fitz.LINK_URI, "from": rect, "uri": link["uri"]}
                    )
        else:
            area = template.rect.get_area()
            for drawing in template.get_drawings():
                rect = fitz.Rect(drawing.get("rect"))
                if drawing.get("fill") and rect.get_area() > 0.1 * area:
                    page.draw_rect(
                        rect,
                        color=None,
                        fill=drawing["fill"],
                        fill_opacity=drawing.get("fill_opacity") or 1,
                    )

    aliases: dict[tuple[int, str], str] = {}
    bullet_docs: dict[tuple[int, int | None], fitz.Document] = {}

    def bullet_source(pno: int, line_id: int | None, text_x: float) -> fitz.Document:
        """A copy of the page holding only the bullet glyph's text (if any)."""
        key = (pno, line_id)
        if key not in bullet_docs:
            tmp = fitz.open()
            tmp.insert_pdf(src, from_page=pno, to_page=pno)
            rects = [
                _thin(ln) for ln in composer.model.page_lines(pno) if ln.id != line_id
            ]
            if line_id is not None:
                line = next(ln for ln in composer.model.lines if ln.id == line_id)
                rects.append(_thin(line, text_x))
            _redact(tmp[0], rects, **_TEXT_ONLY)
            bullet_docs[key] = tmp
        return bullet_docs[key]

    def draw_text(
        page: fitz.Page, slot: int, x: float, baseline: float, text: str, style: Style
    ) -> float:
        font = composer.fonts.resolve(style, text)
        name = aliases.get((slot, font.name), "")
        if not name:
            name = _page_font(page, slot, font)
            aliases[(slot, font.name)] = name
        page.insert_text(
            (x, baseline), text, fontname=name, fontsize=style.size, color=style.color
        )
        return x + font.font.text_length(text, fontsize=style.size)

    def draw_block(
        page: fitz.Page, slot: int, block: Block, first_baseline: float
    ) -> None:
        for index, line in enumerate(block.laid_out):
            baseline = first_baseline + index * block.pitch
            if index == 0:
                for rule_page, rule_clip, rule_baseline in block.decorations:
                    shift = baseline - rule_baseline
                    page.show_pdf_page(
                        rule_clip + (0, shift, 0, shift),
                        bullet_source(rule_page, None, 0.0),
                        0,
                        clip=rule_clip,
                    )
            if (
                index == 0
                and block.share is None
                and not block.replaces
                and block.bullet_clip
            ):
                bullet_page, clip, source_baseline, line_id, text_x = block.bullet_clip
                shift = baseline - source_baseline
                page.show_pdf_page(
                    clip + (0, shift, 0, shift),
                    bullet_source(bullet_page, line_id, text_x),
                    0,
                    clip=clip,
                )
            end = None
            for x, token, style in line:
                end = draw_text(page, slot, x, baseline, token, style)
            if line and end is not None:
                rect = (
                    line[0][0] - 1,
                    baseline - block.ascent,
                    end + 1,
                    baseline + block.descent,
                )
                highlights.append((slot, rect, block.change_id))
            if highlight and line and end is not None:
                page.draw_rect(
                    fitz.Rect(rect),
                    color=None,
                    fill=(0.55, 0.85, 0.6),
                    fill_opacity=0.35,
                )

    row_index = {
        id(row): index
        for rows in composer.rows.values()
        for index, row in enumerate(rows)
    }

    def draw_run(
        page: fitz.Page, pno: int, dy: float, rows: list[Row], *, text_only: bool
    ) -> None:
        """Draw neighbouring rows once, from a copy holding only their text.

        A clip hides content only on screen: text extractors (and ATS
        parsers) still read everything in the copied page. Rows that stay in
        place bring only their text; their graphics are in the static layer.
        """
        keep = {line.id for row in rows for line in row.lines}
        tmp = fitz.open()
        tmp.insert_pdf(src, from_page=pno, to_page=pno)
        if text_only:
            _redact(
                tmp[0],
                [fitz.Rect(tmp[0].rect)],
                images=fitz.PDF_REDACT_IMAGE_REMOVE,
                graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
                text=fitz.PDF_REDACT_TEXT_NONE,
            )
        rects = [
            _thin(line)
            for line in composer.model.page_lines(pno)
            if line.id not in keep
        ]
        rects += [_thin(line, start) for row in rows for line, start in _excluded(row)]
        if rects:
            _redact(tmp[0], rects, **_TEXT_ONLY)
        row_rects = [fitz.Rect(row.x0, row.top, row.x1, row.bottom) for row in rows]
        clip = fitz.Rect(row_rects[0])
        for rect in row_rects[1:]:
            clip |= rect
        if clip.is_empty or clip.height <= 0:
            return
        page.show_pdf_page(clip + (0, dy, 0, dy), tmp, 0, clip=clip)
        if text_only:
            return
        for link in src[pno].get_links():
            rect = fitz.Rect(link["from"])
            centre = (rect.tl + rect.br) / 2
            if link.get("kind") == fitz.LINK_URI and any(
                r.contains(centre) for r in row_rects
            ):
                page.insert_link(
                    {
                        "kind": fitz.LINK_URI,
                        "from": rect + (0, dy, 0, dy),
                        "uri": link["uri"],
                    }
                )

    for slot in range(len(slots)):
        if slot not in rebuilt:
            continue
        page = out[slot]
        sequence = [p for p in placements if p.page_slot == slot]
        position = 0
        while position < len(sequence):
            placement = sequence[position]
            item = placement.item
            if not isinstance(item, Row):
                baseline = (
                    placement.baseline
                    if placement.baseline is not None
                    else item.first_baseline(placement.top)
                )
                draw_block(page, slot, item, baseline)
                position += 1
                continue
            dy = placement.top - item.top
            run = [item]
            following = position + 1
            while following < len(sequence) and not (
                run[-1].replaced or run[-1].appended
            ):
                nxt = sequence[following].item
                if (
                    not isinstance(nxt, Row)
                    or nxt.page != item.page
                    or nxt.chain != item.chain
                    or row_index[id(nxt)] != row_index[id(run[-1])] + 1
                    or abs((sequence[following].top - nxt.top) - dy) > 0.01
                    or (id(nxt) in stationary) != (id(item) in stationary)
                ):
                    break
                run.append(nxt)
                following += 1
            draw_run(page, item.page, dy, run, text_only=id(item) in stationary)
            last = run[-1]
            for line_id, block in [*last.replaced.items(), *last.appended.items()]:
                line = next(ln for ln in last.lines if ln.id == line_id)
                draw_block(page, slot, block, line.baseline + dy)
            position = following
    try:
        out.subset_fonts()
    except Exception:  # noqa: BLE001 - subsetting only reduces file size
        pass
    return out.tobytes(garbage=3, deflate=True), highlights


def _extracted_text(pdf: bytes) -> str:
    """Text as a parser that ignores clipping (pypdf, most ATS) reads it."""
    reader = pypdf.PdfReader(io.BytesIO(pdf))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def _verify(composer: _Composer, pdf: bytes) -> bool:
    """Every original word survives once, and exactly the new words appear.

    Checked both as rendered (PyMuPDF) and as a clip-unaware parser reads
    the file, so hidden duplicate text can never slip through.
    """
    original = "".join(
        page.get_text() for page in fitz.open(stream=composer.source, filetype="pdf")
    )
    expected = _words(original)
    expected.subtract(_words(" ".join(composer.removed_text)))
    expected.update(_words(" ".join(composer.added_text)))
    actual = _words(
        "".join(page.get_text() for page in fitz.open(stream=pdf, filetype="pdf"))
    )
    if +expected != actual:
        return False
    parsed_before = _words(_extracted_text(composer.source))
    parsed_before.subtract(_words(" ".join(composer.removed_text)))
    parsed_before.update(_words(" ".join(composer.added_text)))
    return +parsed_before == _words(_extracted_text(pdf))


def _attempt(
    source: bytes, changes: list[dict[str, Any]], highlight: bool
) -> tuple[bytes, list, list[str]]:
    """Render ``changes`` in place; returns pdf, highlights and unplaceable ids."""
    modes: dict[int, str] = {}
    for _ in range(4):
        composer = _Composer(source, fitz.open(stream=source, filetype="pdf"), modes)
        resolver = _Resolver(composer.model, composer.starts_bullet)
        ops: list[_Op] = []
        failed: list[str] = []
        for change in changes:
            try:
                resolved = resolver.resolve(change)
            except InplaceEditError:
                failed.append(str(change.get("change_id")))
                continue
            ops.extend(resolved if isinstance(resolved, list) else [resolved])
            resolver.block_texts[str(change.get("change_id"))] = re.sub(
                r"\s+", " ", str(change.get("content") or "")
            )
        forced = False
        for op in ops:
            for line in [*op.lines, *([op.anchor] if op.anchor else [])]:
                if line.region == "F" and composer._columns(line.page):
                    modes[line.page] = "rows"
                    forced = True
        if forced:
            continue
        composer.build_rows()
        for op in ops:
            try:
                composer.apply(op)
            except InplaceEditError:
                failed.append(str(op.change.get("change_id")))
        composer.join_line_edits()
        slots, placements = composer.layout()
        # Moving a column under full-width lines would overlap them: lay that
        # page out by rows instead (both columns move together).
        conflict = False
        for placement in placements:
            item = placement.item
            if (
                isinstance(item, Row)
                and item.chain in {"L", "R"}
                and abs(placement.top - item.top) > 0.05
            ):
                if any(
                    ln.region == "F" and ln.y0 > item.top
                    for ln in composer.model.page_lines(item.page)
                ):
                    modes[item.page] = "rows"
                    conflict = True
        if conflict:
            continue
        pdf, highlights = _render(composer, slots, placements, highlight)
        if not _verify(composer, pdf):
            raise InplaceEditError("edited PDF failed verification")
        return pdf, highlights, failed
    raise InplaceEditError("layout did not settle")


def document_sections(source: bytes) -> set[str]:
    """Sections whose heading the PDF has and that hold some text.

    Fix My Resume only writes into these: it never adds a section the
    candidate's own resume does not have.
    """
    try:
        doc = fitz.open(stream=source, filetype="pdf")
        model = PdfModel(doc)
    except Exception:  # noqa: BLE001 - unreadable PDF: no known sections
        return set()
    return {
        line.section
        for line in model.lines
        if line.section and not line.heading and line.region != "S"
    }


def _ids(changes: list[dict[str, Any]]) -> list[str]:
    return [str(change["change_id"]) for change in changes]


def edit_pdf_in_place(
    source: bytes, changes: list[dict[str, Any]], *, highlight: bool = False
) -> InplaceResult:
    """Apply ``changes`` to the original PDF; report those that cannot be placed.

    Every change is written into its own section of the candidate's pages;
    one that cannot be placed safely is left out and reported in
    ``fallback_ids`` (the caller does not add it anywhere else).
    """
    changes = [
        change
        for change in changes
        if isinstance(change, dict) and change.get("change_id")
    ]
    try:
        doc = fitz.open(stream=source, filetype="pdf")
    except Exception as exc:  # noqa: BLE001
        raise InplaceEditError("PDF cannot be opened") from exc
    if not changes:
        return InplaceResult(source, [], [], [])
    if (
        doc.needs_pass
        or doc.page_count == 0
        or sum(len(page.get_text().strip()) for page in doc) < 20
    ):
        return InplaceResult(source, [], _ids(changes), [])
    try:
        pdf, highlights, failed = _attempt(source, changes, highlight)
        if not failed:
            return InplaceResult(pdf, _ids(changes), [], highlights)
        accepted = [
            change for change in changes if str(change["change_id"]) not in failed
        ]
        if not accepted:
            return InplaceResult(source, [], failed, [])
        pdf, highlights, _ = _attempt(source, accepted, highlight)
        return InplaceResult(pdf, _ids(accepted), failed, highlights)
    except InplaceEditError:
        pass
    # Something in the batch is unsafe together: keep, in order, every change
    # that still renders and verifies with those already accepted.
    accepted = []
    fallback: list[str] = []
    for change in changes:
        try:
            _pdf, _highlights, failed = _attempt(source, [*accepted, change], False)
        except InplaceEditError:
            fallback.append(str(change["change_id"]))
            continue
        if failed:
            fallback.append(str(change["change_id"]))
        else:
            accepted.append(change)
    if not accepted:
        return InplaceResult(source, [], fallback, [])
    pdf, highlights, _ = _attempt(source, accepted, highlight)
    return InplaceResult(pdf, _ids(accepted), fallback, highlights)

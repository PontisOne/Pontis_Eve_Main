"""The candidate's own PDF as sections, entries, bullets and skills.

The section view of Fix My Resume shows this outline with an X (remove) and
up/down (move) on each item. Items are keyed by their first line in the
original upload, so a key stays valid however many changes are replayed.

Removing and moving happen inside the original pages: whole rows are taken
out or reordered within one page column, and the flow below closes up. An
item that shares a row with other text, spans a page or column, or sits on
a page that cannot be edited safely is not offered for that action.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .pdf_inplace_editor import Line, Row, _Composer

# Sections whose items are bullets/lines under entries.
ENTRY_SECTIONS = {"work_experience", "projects", "education", "certifications"}
SKILL_SEPARATORS = re.compile(r"\s*(?:,|;|\||•|·)\s*")
NOT_SAFE = "This part of your resume can't be moved without breaking its layout."
NO_NEIGHBOUR = "Already at the edge."


@dataclass
class Item:
    key: str
    kind: str  # section | entry | bullet | skill
    section: str
    lines: list[Line]
    children: list[Item] = field(default_factory=list)
    parent: Item | None = None
    label: str = ""

    @property
    def text(self) -> str:
        return "\n".join(line.text[line.text_start() :].strip() for line in self.lines)


def _body_style(lines: list[Line]) -> Any:
    counts: Counter[Any] = Counter()
    for line in lines:
        for ch in line.chars:
            if ch.c.strip():
                counts[ch.style] += 1
    return counts.most_common(1)[0][0] if counts else None


def _skill_items(section: Item, lines: list[Line]) -> None:
    for line in lines:
        body = line.text[line.text_start() :]
        head, colon, rest = body.partition(":")
        values = rest if colon and len(head) <= 40 else body
        for index, token in enumerate(SKILL_SEPARATORS.split(values)):
            token = token.strip(" .")
            if token:
                section.children.append(
                    Item(
                        f"skill:{line.id}:{index}",
                        "skill",
                        section.section,
                        [line],
                        parent=section,
                        label=token,
                    )
                )


def _entry_items(section: Item, lines: list[Line], composer: _Composer) -> None:
    body = _body_style(lines)

    def bullet_start(line: Line) -> bool:
        if line.has_text_bullet():
            return True
        try:
            return composer._bullet_for(line) is not None
        except Exception:  # noqa: BLE001 - a line outside the flows has no bullet
            return False

    starts = {line.id: bullet_start(line) for line in lines}
    headers = {
        line.id: not starts[line.id] and line.dominant_style() != body for line in lines
    }
    flat = not any(headers.values())
    entry: Item | None = None
    bullet: Item | None = None
    for line in lines:
        if flat:
            # A plain list (certifications, one-line education): every
            # bullet or line is an entry; wrapped lines stay with it.
            if (
                entry is None
                or starts[line.id]
                or not entry.lines
                or (not starts[entry.lines[0].id] and line.x0 <= entry.lines[0].x0 + 1)
            ):
                entry = Item(
                    f"entry:{line.id}", "entry", section.section, [line], parent=section
                )
                section.children.append(entry)
            else:
                entry.lines.append(line)
            continue
        if headers[line.id]:
            if (
                entry is None
                or entry.children
                or len(entry.lines) > 3
                or any(not headers[ln.id] for ln in entry.lines)
            ):
                entry = Item(
                    f"entry:{line.id}", "entry", section.section, [], parent=section
                )
                section.children.append(entry)
            entry.lines.append(line)
            bullet = None
            continue
        if entry is None:
            entry = Item(
                f"entry:{line.id}", "entry", section.section, [], parent=section
            )
            section.children.append(entry)
        if starts[line.id]:
            bullet = Item(
                f"bullet:{line.id}", "bullet", section.section, [line], parent=entry
            )
            entry.children.append(bullet)
            entry.lines.append(line)
        elif bullet is not None:
            bullet.lines.append(line)
            entry.lines.append(line)
        else:
            entry.lines.append(line)
    for item in section.children:
        item.label = (
            item.lines[0].text[item.lines[0].text_start() :].strip()
            if item.lines
            else ""
        )
        for child in item.children:
            child.label = child.text.replace("\n", " ")


def build_outline(composer: _Composer) -> list[Item]:
    """Sections in reading order, each with its entries, bullets or skills."""
    model = composer.model
    sections: list[Item] = []
    seen: set[str] = set()
    for line in model.reading_order():
        if not line.heading or line.heading in seen:
            continue
        seen.add(line.heading)
        body = model.section_lines(line.heading)
        item = Item(
            f"section:{line.id}",
            "section",
            line.heading,
            [line, *body],
            label=line.text.strip(),
        )
        if line.heading == "skills":
            _skill_items(item, body)
        elif line.heading in ENTRY_SECTIONS:
            _entry_items(item, body, composer)
        for child in item.children:
            child.parent = item
            for grandchild in child.children:
                grandchild.parent = child
        sections.append(item)
    return sections


def iter_items(items: list[Item]):
    for item in items:
        yield item
        yield from iter_items(item.children)


# -- feasibility ---------------------------------------------------------------


def item_rows(composer: _Composer, item: Item) -> list[Row] | None:
    """The rows holding exactly this item's lines, or None if shared/unsafe."""
    ids = {line.id for line in item.lines}
    rows: list[Row] = []
    for line in item.lines:
        if line.page in composer.model.unsafe_pages:
            return None
        try:
            row = composer._row_of(line)
        except Exception:  # noqa: BLE001 - not part of an editable flow
            return None
        if any(member.id not in ids for member in row.lines):
            return None
        if all(row is not other for other in rows):
            rows.append(row)
    return rows or None


def _range(order: list[Row], rows: list[Row]) -> tuple[int, int] | None:
    positions = sorted(
        index for index, row in enumerate(order) if any(row is r for r in rows)
    )
    if not positions or positions[-1] - positions[0] + 1 != len(positions):
        return None
    return positions[0], positions[-1] + 1


class OutlineState:
    """The outline as it reads after this job's changes, and its row order."""

    def __init__(self, composer: _Composer):
        self.composer = composer
        self.sections = build_outline(composer)
        self.by_key = {item.key: item for item in iter_items(self.sections)}
        self.removed: set[str] = set()
        self.order: dict[tuple[int, str], list[Row]] = {
            key: list(rows) for key, rows in composer.rows.items()
        }

    def siblings(self, item: Item) -> list[Item]:
        return item.parent.children if item.parent else self.sections

    def _chain(self, rows: list[Row]) -> tuple[int, str] | None:
        chains = {(row.page, row.chain) for row in rows}
        return next(iter(chains)) if len(chains) == 1 else None

    def neighbour(self, item: Item, direction: str) -> Item | None:
        siblings = [s for s in self.siblings(item) if s.key not in self.removed]
        index = next((i for i, s in enumerate(siblings) if s is item), None)
        if index is None:
            return None
        target = index - 1 if direction == "up" else index + 1
        return siblings[target] if 0 <= target < len(siblings) else None

    def move_plan(
        self, item: Item, direction: str
    ) -> tuple[tuple[int, str], int, int, int] | str:
        """(chain, start, split, end) of the two row ranges to swap, or why not."""
        other = self.neighbour(item, direction)
        if other is None:
            return NO_NEIGHBOUR
        first, second = (other, item) if direction == "up" else (item, other)
        rows_a = item_rows(self.composer, first)
        rows_b = item_rows(self.composer, second)
        if rows_a is None or rows_b is None:
            return NOT_SAFE
        chain = self._chain([*rows_a, *rows_b])
        if chain is None:
            return NOT_SAFE
        order = self.order.get(chain) or []
        range_a, range_b = _range(order, rows_a), _range(order, rows_b)
        if range_a is None or range_b is None or range_a[1] > range_b[0]:
            return NOT_SAFE
        between = order[range_a[1] : range_b[0]]
        if any(not row.removed for row in between):
            return NOT_SAFE
        return chain, range_a[0], range_a[1], range_b[1]

    def move(self, item: Item, direction: str) -> bool:
        plan = self.move_plan(item, direction)
        if isinstance(plan, str):
            return False
        chain, start, split, end = plan
        order = self.order[chain]
        self.order[chain] = (
            order[:start] + order[split:end] + order[start:split] + order[end:]
        )
        siblings = self.siblings(item)
        other = self.neighbour(item, direction)
        a, b = siblings.index(item), siblings.index(other)
        siblings[a], siblings[b] = siblings[b], siblings[a]
        return True

    def can_remove(self, item: Item) -> bool:
        if item.kind == "skill":
            return item.lines[0].page not in self.composer.model.unsafe_pages
        return item_rows(self.composer, item) is not None

    def remove(self, item: Item) -> list[Row] | None:
        """Mark the item removed and return its rows; None if it cannot be."""
        rows = [] if item.kind == "skill" else item_rows(self.composer, item)
        if rows is None:
            return None
        self.removed.add(item.key)
        for child in iter_items(item.children):
            self.removed.add(child.key)
        return rows

    def describe(self, text_of: Any = None) -> list[dict[str, Any]]:
        """The outline for the section view, with what each item allows."""

        def node(item: Item) -> dict[str, Any] | None:
            if item.key in self.removed:
                return None
            up, down = self.move_plan(item, "up"), self.move_plan(item, "down")
            movable = item.kind != "skill"
            label = text_of(item) if text_of else item.label
            return {
                "key": item.key,
                "kind": item.kind,
                "section": item.section,
                "label": label,
                "text": item.text,
                "can_remove": self.can_remove(item),
                "can_move_up": movable and not isinstance(up, str),
                "can_move_down": movable and not isinstance(down, str),
                # Shown when up/down is off for layout reasons, not at an edge.
                "move_note": NOT_SAFE if movable and NOT_SAFE in (up, down) else None,
                "children": [n for n in (node(child) for child in item.children) if n],
            }

        return [n for n in (node(item) for item in self.sections) if n]

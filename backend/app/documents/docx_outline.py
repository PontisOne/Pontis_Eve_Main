"""The candidate's own DOCX as sections, entries, bullets and skills.

The DOCX counterpart of ``pdf_outline``: the section view removes and moves
whole paragraphs of the uploaded file. Items are keyed by their first
paragraph's index in the original upload.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from docx.document import Document as DocumentType
from docx.text.paragraph import Paragraph

from .section_mapper import section_for_heading

ENTRY_SECTIONS = {"work_experience", "projects", "education", "certifications"}
SKILL_SEPARATORS = re.compile(r"\s*(?:,|;|\||•|·)\s*")
BULLET_CHARS = "•▪◦●○■□➢►-–*·"
NO_NEIGHBOUR = "Already at the edge."
NOT_SAFE = "This part of your resume can't be moved without breaking its layout."


@dataclass
class DocxItem:
    key: str
    kind: str
    section: str
    paragraphs: list[Paragraph]
    children: list[DocxItem] = field(default_factory=list)
    parent: DocxItem | None = None
    label: str = ""

    @property
    def text(self) -> str:
        return "\n".join(p.text.strip() for p in self.paragraphs)


def _is_bullet(paragraph: Paragraph) -> bool:
    if paragraph.text.strip()[:1] in BULLET_CHARS:
        return True
    style = getattr(paragraph.style, "name", "") or ""
    if "List" in style:
        return True
    p_pr = paragraph._p.pPr
    return p_pr is not None and p_pr.numPr is not None


def build_docx_outline(document: DocumentType) -> list[DocxItem]:
    paragraphs = list(document.paragraphs)
    index_of = {id(p._p): i for i, p in enumerate(paragraphs)}
    sections: list[DocxItem] = []
    current: DocxItem | None = None
    body: list[Paragraph] = []

    def close() -> None:
        if current is None:
            return
        current.paragraphs.extend(p for p in body if p.text.strip())
        _fill(current, [p for p in body if p.text.strip()], index_of)

    for paragraph in paragraphs:
        section = section_for_heading(paragraph.text)
        if section and section not in {item.section for item in sections}:
            close()
            current = DocxItem(
                f"section:{index_of[id(paragraph._p)]}",
                "section",
                section,
                [paragraph],
                label=paragraph.text.strip(),
            )
            sections.append(current)
            body = []
        elif current is not None:
            body.append(paragraph)
    close()
    return sections


def _fill(section: DocxItem, body: list[Paragraph], index_of: dict[int, int]) -> None:
    if section.section == "skills":
        for paragraph in body:
            text = paragraph.text.strip().lstrip(BULLET_CHARS).strip()
            head, colon, rest = text.partition(":")
            values = rest if colon and len(head) <= 40 else text
            for n, token in enumerate(SKILL_SEPARATORS.split(values)):
                token = token.strip(" .")
                if token:
                    section.children.append(
                        DocxItem(
                            f"skill:{index_of[id(paragraph._p)]}:{n}",
                            "skill",
                            section.section,
                            [paragraph],
                            parent=section,
                            label=token,
                        )
                    )
        return
    if section.section not in ENTRY_SECTIONS:
        return
    bullets = {id(p._p): _is_bullet(p) for p in body}
    flat = all(bullets.values()) or not any(bullets.values())
    entry: DocxItem | None = None
    for paragraph in body:
        key = index_of[id(paragraph._p)]
        if flat:
            entry = DocxItem(
                f"entry:{key}", "entry", section.section, [paragraph], parent=section
            )
            section.children.append(entry)
            continue
        if not bullets[id(paragraph._p)]:
            if entry is None or entry.children or len(entry.paragraphs) >= 3:
                entry = DocxItem(
                    f"entry:{key}", "entry", section.section, [], parent=section
                )
                section.children.append(entry)
            entry.paragraphs.append(paragraph)
            continue
        if entry is None:
            entry = DocxItem(
                f"entry:{key}", "entry", section.section, [], parent=section
            )
            section.children.append(entry)
        entry.children.append(
            DocxItem(
                f"bullet:{key}",
                "bullet",
                section.section,
                [paragraph],
                parent=entry,
            )
        )
        entry.paragraphs.append(paragraph)
    for item in section.children:
        item.label = item.paragraphs[0].text.strip() if item.paragraphs else ""
        for child in item.children:
            child.label = child.text.lstrip(BULLET_CHARS).strip()


def _iter(items: list[DocxItem]):
    for item in items:
        yield item
        yield from _iter(item.children)


class DocxOutlineState:
    """Removes and moves applied to one open document."""

    def __init__(self, document: DocumentType):
        self.document = document
        self.sections = build_docx_outline(document)
        self.by_key = {item.key: item for item in _iter(self.sections)}
        self.removed: set[str] = set()

    def siblings(self, item: DocxItem) -> list[DocxItem]:
        return item.parent.children if item.parent else self.sections

    def neighbour(self, item: DocxItem, direction: str) -> DocxItem | None:
        siblings = [s for s in self.siblings(item) if s.key not in self.removed]
        index = next((i for i, s in enumerate(siblings) if s is item), None)
        if index is None:
            return None
        target = index - 1 if direction == "up" else index + 1
        return siblings[target] if 0 <= target < len(siblings) else None

    @staticmethod
    def _elements(item: DocxItem) -> list[Any]:
        """The item's paragraphs in their current order in the body."""
        elements = [p._p for p in item.paragraphs if p._p.getparent() is not None]
        return sorted(elements, key=lambda el: el.getparent().index(el))

    def move_plan(self, item: DocxItem, direction: str) -> tuple[list, list] | str:
        other = self.neighbour(item, direction)
        if other is None:
            return NO_NEIGHBOUR
        first, second = (other, item) if direction == "up" else (item, other)
        a, b = self._elements(first), self._elements(second)
        if not a or not b:
            return NOT_SAFE
        # The two items must sit next to each other in the body: only empty
        # paragraphs may lie between them (tables or text would be skipped).
        node = a[-1].getnext()
        while node is not None and node is not b[0]:
            if node.tag.rsplit("}", 1)[-1] != "p" or "".join(node.itertext()).strip():
                return NOT_SAFE
            node = node.getnext()
        if node is None:
            return NOT_SAFE
        return a, b

    def move(self, item: DocxItem, direction: str) -> bool:
        plan = self.move_plan(item, direction)
        if isinstance(plan, str):
            return False
        first, second = plan
        anchor = second[-1]
        for element in reversed(first):
            anchor.addnext(element)
        siblings = self.siblings(item)
        other = self.neighbour(item, direction)
        i, j = siblings.index(item), siblings.index(other)
        siblings[i], siblings[j] = siblings[j], siblings[i]
        return True

    def remove(self, item: DocxItem) -> bool:
        if item.kind == "skill":
            return False
        for element in self._elements(item):
            element.getparent().remove(element)
        self.removed.add(item.key)
        for child in _iter(item.children):
            self.removed.add(child.key)
        return True

    def describe(self, text_of: Any = None) -> list[dict[str, Any]]:
        def node(item: DocxItem) -> dict[str, Any] | None:
            if item.key in self.removed:
                return None
            up, down = self.move_plan(item, "up"), self.move_plan(item, "down")
            movable = item.kind != "skill"
            return {
                "key": item.key,
                "kind": item.kind,
                "section": item.section,
                "label": text_of(item) if text_of else item.label,
                "text": item.text,
                "can_remove": True,
                "can_move_up": movable and not isinstance(up, str),
                "can_move_down": movable and not isinstance(down, str),
                "move_note": NOT_SAFE if movable and NOT_SAFE in (up, down) else None,
                "children": [n for n in (node(c) for c in item.children) if n],
            }

        return [n for n in (node(item) for item in self.sections) if n]

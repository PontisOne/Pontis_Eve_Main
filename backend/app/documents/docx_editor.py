"""Style-preserving DOCX resume edits.

This service edits a copy of the original package. It never reconstructs a
document from parsed profile JSON and never mutates the source file.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from docx import Document
from docx.oxml import OxmlElement
from docx.document import Document as DocumentType
from docx.text.paragraph import Paragraph

from .docx_outline import DocxOutlineState, _is_bullet
from .section_mapper import section_for_heading
from .text_diff import narrow_edit, token_pattern, words_pattern

SUPPORTED_SECTIONS = {
    "header",
    "summary",
    "skills",
    "work_experience",
    "projects",
    "education",
    "certifications",
}
SUPPORTED_ACTIONS = {
    "add_entry",
    "update_entry",
    "add_detail",
    "add_skill",
    "replace_text",
    "remove_text",
    "remove_item",
    "move_item",
}
# A list separator next to a removed skill ("Python, Docker, SQL").
_SEPARATOR = r"[ \t]*(?:,|;|\||•|·|/)[ \t]*"


class UnsupportedDocxEdit(ValueError):
    """The document structure is not safe for an automatic edit."""


def _copy_paragraph_format(source: Paragraph, target: Paragraph) -> None:
    target.style = source.style
    target.paragraph_format.alignment = source.paragraph_format.alignment
    target.paragraph_format.left_indent = source.paragraph_format.left_indent
    target.paragraph_format.right_indent = source.paragraph_format.right_indent
    target.paragraph_format.first_line_indent = source.paragraph_format.first_line_indent
    target.paragraph_format.space_before = source.paragraph_format.space_before
    target.paragraph_format.space_after = source.paragraph_format.space_after
    target.paragraph_format.line_spacing = source.paragraph_format.line_spacing


def _copy_run_format(source: Paragraph, target_run: Any) -> None:
    source_run = next(iter(source.runs), None)
    if source_run is None:
        return
    target_run.font.name = source_run.font.name
    target_run.font.size = source_run.font.size
    target_run.font.bold = source_run.font.bold
    target_run.font.italic = source_run.font.italic
    target_run.font.underline = source_run.font.underline
    target_run.font.color.rgb = source_run.font.color.rgb


def _insert_after(paragraph: Paragraph, text: str, *, bullet: bool = False) -> Paragraph:
    new_element = OxmlElement("w:p")
    paragraph._p.addnext(new_element)
    inserted = Paragraph(new_element, paragraph._parent)
    _copy_paragraph_format(paragraph, inserted)
    if bullet:
        inserted.style = paragraph.style if "List" in paragraph.style.name else "List Bullet"
    run = inserted.add_run(text)
    _copy_run_format(paragraph, run)
    return inserted


_SKILL_SEPARATORS = (" | ", " • ", " · ", ", ", "; ", ",", "|")


def _add_skill(document: Document, heading: Paragraph, skill: str) -> None:
    """Put a skill in the group it belongs to ("Cloud: AWS, Docker" gains
    ", Kubernetes"), else at the end of the list; never above the others."""
    from app.resume_fix.skill_place import best_group

    lines = [p for p in _section_paragraphs(document, heading) if p.text.strip()]
    if not lines:
        _insert_after(heading, skill, bullet=True)
        return
    groups = [
        (head, rest)
        for head, colon, rest in (p.text.partition(":") for p in lines)
        if colon and head.strip() and len(head.strip()) <= 40
    ]
    grouped = [
        p for p in lines if ":" in p.text and len(p.text.partition(":")[0].strip()) <= 40
    ]
    index = best_group(skill, groups) if len(groups) == len(grouped) else None
    target = grouped[index] if index is not None and grouped else lines[-1]
    body = target.text.partition(":")[2] if index is not None else target.text
    separator = next((sep for sep in _SKILL_SEPARATORS if sep in body), None)
    if separator is None and index is None:
        _insert_after(target, skill, bullet="List" in target.style.name)
        return
    separator = separator or ", "
    if not separator.endswith(" "):
        separator += " "
    if not body.strip():
        separator = " "
    last_run = next((run for run in reversed(target.runs) if run.text.strip()), None)
    run = target.add_run(f"{separator}{skill}")
    if last_run is not None:
        run.font.name = last_run.font.name
        run.font.size = last_run.font.size
        run.font.bold = last_run.font.bold
        run.font.italic = last_run.font.italic
        run.font.color.rgb = last_run.font.color.rgb


def _paragraphs(document: Document) -> list[Paragraph]:
    return list(document.paragraphs)


def _section_paragraphs(document: Document, heading: Paragraph) -> list[Paragraph]:
    paragraphs = _paragraphs(document)
    heading_index = next((index for index, paragraph in enumerate(paragraphs) if paragraph._p is heading._p), None)
    if heading_index is None:
        raise UnsupportedDocxEdit("The DOCX section heading could not be resolved.")
    start = heading_index + 1
    for index in range(start, len(paragraphs)):
        if section_for_heading(paragraphs[index].text):
            return paragraphs[start:index]
    return paragraphs[start:]


def _resolve_entry(
    document: Document,
    heading: Paragraph,
    change: dict[str, Any],
) -> Paragraph:
    candidates = [p for p in _section_paragraphs(document, heading) if p.text.strip()]
    identifier = str(change.get("target_entry_identifier") or "").strip().casefold()
    if identifier:
        matches = [p for p in candidates if identifier in p.text.casefold()]
        if len(matches) != 1:
            raise UnsupportedDocxEdit("DOCX entry target is ambiguous or was not found.")
        return matches[0]
    target_index = change.get("target_entry")
    if isinstance(target_index, int) and 0 <= target_index < len(candidates):
        return candidates[target_index]
    raise UnsupportedDocxEdit("A stable DOCX entry target is required.")


# A new experience line goes after this many of the role's own bullets (or
# after the last one of a shorter role).
DETAIL_AFTER_BULLETS = 2


def _detail_anchor(
    document: DocumentType, heading: Paragraph, entry: Paragraph
) -> Paragraph:
    """The paragraph a new bullet of ``entry`` is inserted after."""
    paragraphs = _section_paragraphs(document, heading)
    index = next((i for i, p in enumerate(paragraphs) if p._p is entry._p), None)
    if index is None or _is_bullet(entry):
        # A list of one-line entries: the next bullet is another entry.
        return entry
    bullets = []
    for paragraph in paragraphs[index + 1 :]:
        if not paragraph.text.strip():
            continue
        if not _is_bullet(paragraph):
            break
        bullets.append(paragraph)
    if not bullets:
        return entry
    return bullets[min(DETAIL_AFTER_BULLETS, len(bullets)) - 1]


def _collapse_space(value: str) -> str:
    return " ".join(str(value or "").split())


def _text_pattern(original: str) -> re.Pattern[str]:
    words = _collapse_space(original).split(" ")
    return re.compile(words_pattern(words), re.IGNORECASE)


def _whole_paragraph(paragraph: Paragraph, match: re.Match[str], text: str) -> bool:
    """The match is the paragraph's whole text (apart from a bullet)."""
    before = re.sub(r"[\s•\-–*·]", "", text[: match.start()])
    return not before and not text[match.end() :].strip(" .;,")


def _remove_paragraph(paragraph: Paragraph) -> None:
    element = paragraph._p
    element.getparent().remove(element)


def _edit_in_runs(
    paragraph: Paragraph, pattern: re.Pattern[str], content: str, remove: bool
) -> bool:
    """Edit inside the one run holding the match, so other runs keep their
    own formatting (a bold company name next to plain dates)."""
    for run in paragraph.runs:
        match = pattern.search(run.text)
        if not match:
            continue
        start, end = match.start(), match.end()
        if remove:
            following = re.match(_SEPARATOR, run.text[end:])
            preceding = re.search(_SEPARATOR + r"$", run.text[:start])
            if following:
                end += following.end()
            elif preceding:
                start = preceding.start()
            content = ""
        else:
            start, end, content = narrow_edit(run.text, start, end, content)
        run.text = run.text[:start] + content + run.text[end:]
        return True
    if not remove:
        # The match spans runs: the words that change may still sit in one.
        current = _collapse_space(paragraph.text)
        match = pattern.search(current)
        if match:
            start, end, narrowed = narrow_edit(
                current, match.start(), match.end(), content
            )
            piece = current[start:end]
            holders = [run for run in paragraph.runs if piece in run.text]
            if piece and len(holders) == 1 and current.count(piece) == 1:
                run = holders[0]
                at = run.text.index(piece)
                run.text = run.text[:at] + narrowed + run.text[at + len(piece) :]
                return True
    return False


def _edit_paragraph_text(
    paragraph: Paragraph, pattern: re.Pattern[str], content: str, remove: bool
) -> None:
    current = _collapse_space(paragraph.text)
    match = pattern.search(current)
    if match is None:
        return
    if remove and _whole_paragraph(paragraph, match, current):
        _remove_paragraph(paragraph)
        return
    if _edit_in_runs(paragraph, pattern, content, remove):
        return
    start, end = match.start(), match.end()
    if remove:
        following = re.match(_SEPARATOR, current[end:])
        preceding = re.search(_SEPARATOR + r"$", current[:start])
        if following:
            end += following.end()
        elif preceding:
            start = preceding.start()
        content = ""
    replaced = current[:start] + content + current[end:]
    runs = list(paragraph.runs)
    if not runs:
        paragraph.add_run(replaced)
        return
    # The match spans runs: keep the first run (and therefore its font) and
    # drop the rest; the paragraph keeps its style, indentation and bullet.
    runs[0].text = replaced
    for run in runs[1:]:
        run._r.getparent().remove(run._r)


def _replace_paragraph_text(
    document: Document, heading: Paragraph | None, change: dict[str, Any]
) -> None:
    """Rewrite or remove wording in one paragraph (or every one, when asked).

    The original text must occur in exactly one paragraph of the section, or
    (when the section has none, or is unknown) of the whole document;
    otherwise the edit is ambiguous and the save is refused.
    """
    original = _collapse_space(change.get("original_text"))
    remove = change.get("action") == "remove_text"
    every = change.get("all_occurrences") is True
    content = "" if remove else str(change.get("content") or "").strip()
    if not original:
        raise UnsupportedDocxEdit("A rewrite needs the original text it replaces.")
    pattern = _text_pattern(original)

    def matching(paragraphs: list[Paragraph]) -> list[Paragraph]:
        return [p for p in paragraphs if pattern.search(_collapse_space(p.text))]

    matches = []
    if heading is not None and not every:
        matches = matching(_section_paragraphs(document, heading))
    if not matches:
        matches = matching(list(_paragraphs(document)))
    if not matches or (len(matches) != 1 and not every):
        raise UnsupportedDocxEdit(
            "The text to rewrite was not found exactly once in the DOCX section."
        )
    for paragraph in matches:
        _edit_paragraph_text(paragraph, pattern, content, remove)


def locate_sections(document: Document) -> dict[str, Paragraph]:
    sections: dict[str, Paragraph] = {}
    for paragraph in _paragraphs(document):
        section = section_for_heading(paragraph.text)
        if section and section not in sections:
            sections[section] = paragraph
    return sections


def apply_changes(source: Path, destination: Path, changes: list[dict[str, Any]]) -> None:
    """Apply approved section changes to a copy of ``source`` atomically."""
    if source.suffix.casefold() != ".docx":
        raise UnsupportedDocxEdit("Only DOCX originals are supported by this editor.")
    if not source.is_file():
        raise FileNotFoundError(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="eve-docx-") as temp_dir:
        working = Path(temp_dir) / source.name
        shutil.copy2(source, working)
        document = Document(str(working))
        sections = locate_sections(document)
        # Keys of the section view point at the original paragraphs.
        outline = DocxOutlineState(document)
        existing_text = {paragraph.text.strip().casefold() for paragraph in _paragraphs(document)}
        for change in changes:
            section = str(change.get("section") or "")
            content = str(change.get("content") or "").strip()
            action = str(change.get("action") or "add_skill" if section == "skills" else change.get("action") or "add_entry")
            if action in {"remove_item", "move_item"}:
                item = outline.by_key.get(str(change.get("item_key") or ""))
                if item is None or item.key in outline.removed:
                    raise UnsupportedDocxEdit("That part of the resume was not found.")
                done = (
                    outline.move(item, str(change.get("direction") or ""))
                    if action == "move_item"
                    else outline.remove(item)
                )
                if not done:
                    raise UnsupportedDocxEdit("That part cannot be changed safely.")
                continue
            rewrite = action in {"replace_text", "remove_text"}
            if (
                (
                    section not in SUPPORTED_SECTIONS
                    and not (rewrite and section == "document")
                )
                or action not in SUPPORTED_ACTIONS
                or (not content and action != "remove_text")
            ):
                raise UnsupportedDocxEdit("Invalid DOCX section change.")
            if not rewrite and content.casefold() in existing_text:
                continue
            heading = sections.get(section)
            skill = outline.by_key.get(str(change.get("item_key") or ""))
            if action == "remove_text" and skill is not None and skill.kind == "skill":
                # The section view names the exact paragraph of the token.
                paragraph = skill.paragraphs[0]
                words = _collapse_space(str(change.get("original_text") or "")).split(" ")
                pattern = re.compile(token_pattern(words), re.IGNORECASE)
                if paragraph._p.getparent() is None or not pattern.search(
                    _collapse_space(paragraph.text)
                ):
                    raise UnsupportedDocxEdit("That skill was not found.")
                _edit_paragraph_text(paragraph, pattern, "", True)
                continue
            if rewrite:
                # A rewrite may target any line (the candidate can edit the
                # page directly); the section only narrows the search.
                _replace_paragraph_text(document, heading, change)
                continue
            if heading is None:
                raise UnsupportedDocxEdit(f"No recognizable {section} heading was found.")
            if action in {"update_entry", "add_detail"}:
                target = _detail_anchor(
                    document, heading, _resolve_entry(document, heading, change)
                )
                _insert_after(target, content, bullet=section in {"work_experience", "projects", "certifications"})
            elif action == "add_entry":
                section_paragraphs = _section_paragraphs(document, heading)
                anchor = section_paragraphs[-1] if section_paragraphs else heading
                _insert_after(anchor, content, bullet=False)
            else:
                _add_skill(document, heading, content)
            existing_text.add(content.casefold())
        temporary_destination = destination.with_name(f".{destination.name}.tmp")
        document.save(str(temporary_destination))
        temporary_destination.replace(destination)

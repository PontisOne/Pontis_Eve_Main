"""Section view of Fix My Resume: the candidate's own file as an outline.

Sections, entries, bullets and skills of the uploaded PDF or DOCX, as they
read with this job's changes: removed items are gone, moved ones are in
their new place, rewritten wording shows its new text, and lines or skills
added for the job are listed too (removing one of those undoes it).
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from app.resume_fix.chat_service import (
    ITEM_ACTIONS,
    TEXT_EDIT_ACTIONS,
    document_text_with_changes,
)

ADDED_ACTIONS = ("add_skill", "add_detail", "add_entry", "update_entry")


def _replay(state: Any, changes: list[dict[str, Any]], *, pdf: bool) -> None:
    for change in changes:
        if change.get("action") not in ITEM_ACTIONS:
            continue
        item = state.by_key.get(str(change.get("item_key") or ""))
        if item is None or item.key in state.removed:
            continue
        if change["action"] == "move_item":
            state.move(item, str(change.get("direction") or ""))
            continue
        rows = state.remove(item)
        if pdf and rows:
            for row in rows:
                row.removed = True


def _added_nodes(changes: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Lines and skills added for this job, by section."""
    nodes: dict[str, list[dict[str, Any]]] = {}
    for change in changes:
        if change.get("action") not in ADDED_ACTIONS or not change.get("change_id"):
            continue
        section = str(change.get("section") or "")
        nodes.setdefault(section, []).append(
            {
                "key": f"change:{change['change_id']}",
                "change_id": str(change["change_id"]),
                "kind": "added",
                "section": section,
                "label": str(change.get("content") or ""),
                "text": str(change.get("content") or ""),
                "can_remove": True,
                "can_move_up": False,
                "can_move_down": False,
                "move_note": None,
                "children": [],
            }
        )
    return nodes


def _prune(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop items whose wording was removed entirely (e.g. a removed skill)."""
    kept = []
    for node in nodes:
        if not str(node.get("label") or "").strip():
            continue
        kept.append({**node, "children": _prune(node.get("children") or [])})
    return kept


def resume_outline(
    original: Path, changes: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The outline of ``original`` with ``changes`` (oldest first) applied."""
    edits = [c for c in changes if c.get("action") in TEXT_EDIT_ACTIONS]

    def label(item: Any) -> str:
        # An edit keyed to one item (the section view's skill) changes only it.
        own = [
            c
            for c in edits
            if not c.get("item_key") or str(c.get("item_key")) == item.key
        ]
        return document_text_with_changes(item.label, own) if own else item.label

    if original.suffix.casefold() == ".docx":
        from docx import Document

        from app.documents.docx_outline import DocxOutlineState

        state = DocxOutlineState(Document(str(original)))
        _replay(state, changes, pdf=False)
    else:
        import fitz

        from app.documents.pdf_inplace_editor import _Composer
        from app.documents.pdf_outline import OutlineState

        source = original.read_bytes()
        composer = _Composer(source, fitz.open(stream=source, filetype="pdf"), {})
        composer.build_rows()
        state = OutlineState(composer)
        _replay(state, changes, pdf=True)
    sections = _prune(state.describe(label))
    added = _added_nodes(changes)
    for section in sections:
        section["children"].extend(added.get(section["section"], []))
    return sections

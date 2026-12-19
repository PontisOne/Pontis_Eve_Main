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
# Header fields a candidate can edit or remove, and the ones Eve and the
# section view confirm before removing (a recruiter needs them).
HEADER_KINDS = ("name", "headline", "email", "phone", "location", "link")
RISKY_KINDS = {"name", "email", "phone"}
HEADER_LABELS = {
    "name": "Name",
    "headline": "Headline",
    "email": "Email",
    "phone": "Phone",
    "location": "Location",
    "link": "Link",
}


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


def _edits_for(edits: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    """Text edits that apply to one part: unkeyed ones, or keyed to it."""
    return [c for c in edits if not c.get("item_key") or str(c["item_key"]) == key]


def _map_parts(original: Path) -> list[Any]:
    if original.suffix.casefold() == ".docx":
        from docx import Document

        from app.documents.docx_map import build_docx_map

        return build_docx_map(Document(str(original)))
    from app.documents.resume_map import build_pdf_map

    return build_pdf_map(original.read_bytes())


def _editor_key(part: Any, docx: bool) -> str:
    """The key the document editors resolve for a skill part: the PDF one
    names the line (``skill:<line>:<n>``); the DOCX one names the body
    paragraph the same way the DOCX outline does (``skill:<n>:0``)."""
    if not docx:
        return str(part.id)
    pieces = str(part.id).split(":")  # skill:p:<n>:<i>
    if len(pieces) == 4 and pieces[1] == "p":
        return f"skill:{pieces[2]}:0"
    return ""


def resume_parts(
    original: Path, changes: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """Personal info and skills from the resume map, as they read with this
    job's changes. Every value carries the key and wording an edit needs."""
    docx = original.suffix.casefold() == ".docx"
    parts = _map_parts(original)
    edits = [c for c in changes if c.get("action") in TEXT_EDIT_ACTIONS]
    header: list[dict[str, Any]] = []
    skills: list[dict[str, Any]] = []
    group = ""
    for part in parts:
        if part.kind == "header":
            for child in part.children:
                if child.kind not in HEADER_KINDS or not child.text.strip():
                    continue
                text = document_text_with_changes(
                    child.text, _edits_for(edits, child.id)
                ).strip()
                if not text:
                    continue
                header.append(
                    {
                        "key": child.id,
                        "kind": child.kind,
                        "section": "document",
                        "label": HEADER_LABELS[child.kind],
                        "text": text,
                        "risky": child.kind in RISKY_KINDS,
                        "sure": child.sure,
                    }
                )
        elif part.kind == "section" and part.section == "skills":
            for child in part.children:
                if child.kind == "skill_group":
                    group = child.text.strip()
                    continue
                if child.kind != "skill":
                    continue
                item_key = _editor_key(child, docx)
                text = document_text_with_changes(
                    child.text, _edits_for(edits, item_key or child.id)
                ).strip()
                if not text:
                    continue  # removed for this job
                skills.append(
                    {
                        "key": child.id,
                        "item_key": item_key,
                        "kind": "skill",
                        "section": "skills",
                        "group": group,
                        "label": text,
                        "text": text,
                        "can_remove": True,
                        "can_move_up": False,
                        "can_move_down": False,
                        "move_note": None,
                        "children": [],
                    }
                )
    return {"header": header, "skills": skills}


def resume_map_context(original: Path) -> dict[str, Any]:
    """The resume split into its parts, compact, for Eve's CONTEXT: which
    words are the name, the email or each skill, and every role with its
    lines, so a request like "remove my name" finds the right words."""
    header: list[dict[str, str]] = []
    sections: list[dict[str, Any]] = []
    for part in _map_parts(original):
        if part.kind == "header":
            header = [
                {"kind": child.kind, "text": child.text.strip()}
                for child in part.children
                if child.kind in HEADER_KINDS and child.text.strip()
            ]
            continue
        if part.kind != "section":
            continue
        section: dict[str, Any] = {
            "section": part.section,
            "heading": part.text.strip(),
        }
        entries = [c for c in part.children if c.kind == "entry"]
        if entries:
            section["entries"] = [
                {
                    "label": (entry.label or entry.text)[:120],
                    "lines": [
                        c.text.strip()[:160]
                        for c in entry.children
                        if c.kind in {"bullet", "text"} and c.text.strip()
                    ],
                }
                for entry in entries
            ]
        skills = [c.text.strip() for c in part.children if c.kind == "skill"]
        if skills:
            section["skills"] = skills
        items = [
            c.text.strip()[:160]
            for c in part.children
            if c.kind in {"item", "text"} and c.text.strip()
        ]
        if items:
            section["items"] = items
        sections.append(section)
    return {"header": header, "sections": sections}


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

        state: Any = DocxOutlineState(Document(str(original)))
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

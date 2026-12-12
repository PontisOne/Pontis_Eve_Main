"""Render a job-specific copy of the candidate's own PDF resume.

Approved changes are written into the candidate's original pages first
(``pdf_inplace_editor``). Only a change that cannot be placed safely there is
added on a continuation page (``pdf_editor``), so the fallback is used only
when there is no other choice.
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .pdf_editor import PdfEditError, apply_continuation_page
from .pdf_inplace_editor import Highlight, edit_pdf_in_place

logger = logging.getLogger(__name__)


@dataclass
class JobResumeRender:
    path: Path
    applied_ids: list[str] = field(default_factory=list)
    fallback_ids: list[str] = field(default_factory=list)
    highlights: list[Highlight] = field(default_factory=list)


def _write_atomic(destination: Path, data: bytes) -> None:
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def render_job_resume_pdf(
    source: Path,
    destination: Path,
    changes: list[dict[str, Any]],
    *,
    highlight: bool = False,
) -> JobResumeRender:
    """Write ``source`` with every change in ``changes`` to ``destination``.

    ``changes`` is the full ordered list for this job (earlier saves first),
    always applied to the untouched original so edits never stack on top of
    an already edited file. Raises ``PdfEditError`` when even the fallback
    cannot represent a change.
    """
    data = source.read_bytes()
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = edit_pdf_in_place(data, changes, highlight=highlight)
        pdf, applied, fallback, highlights = (
            result.pdf,
            result.applied_ids,
            result.fallback_ids,
            result.highlights,
        )
    except Exception:  # noqa: BLE001 - any engine failure means "use the fallback"
        logger.warning(
            "[job-resume-pdf] in-place edit failed; using fallback", exc_info=True
        )
        pdf, applied, highlights = data, [], []
        fallback = [str(change.get("change_id")) for change in changes]
    if not fallback:
        _write_atomic(destination, pdf)
        return JobResumeRender(destination, applied, [], highlights)
    wanted = set(fallback)
    fallback_changes = [
        change for change in changes if str(change.get("change_id")) in wanted
    ]
    staged = destination.with_name(
        f".{destination.stem}.{uuid.uuid4().hex}.inplace.pdf"
    )
    try:
        staged.write_bytes(pdf)
        apply_continuation_page(staged, destination, fallback_changes)
    finally:
        staged.unlink(missing_ok=True)
    logger.info(
        "[job-resume-pdf] applied=%d in place, fallback=%d on continuation page",
        len(applied),
        len(fallback),
    )
    return JobResumeRender(destination, applied, fallback, highlights)


__all__ = ["JobResumeRender", "PdfEditError", "render_job_resume_pdf"]

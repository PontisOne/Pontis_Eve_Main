"""Render a job-specific copy of the candidate's own PDF resume.

Approved changes are written into the right section of the candidate's
original pages (``pdf_inplace_editor``). A change that cannot be placed
there safely is left out and reported in ``unplaced_ids`` so the caller can
tell the candidate: no extra page and no new section is ever added.
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .pdf_editor import PdfEditError
from .pdf_inplace_editor import Highlight, edit_pdf_in_place

logger = logging.getLogger(__name__)


@dataclass
class JobResumeRender:
    path: Path
    applied_ids: list[str] = field(default_factory=list)
    unplaced_ids: list[str] = field(default_factory=list)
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
    """Write ``source`` with the changes that fit in place to ``destination``.

    ``changes`` is the full ordered list for this job (earlier saves first),
    always applied to the untouched original so edits never stack on top of
    an already edited file. Raises ``PdfEditError`` when the original cannot
    be read as a PDF at all.
    """
    data = source.read_bytes()
    if not data.startswith(b"%PDF-"):
        raise PdfEditError("The uploaded resume is not a readable PDF.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = edit_pdf_in_place(data, changes, highlight=highlight)
        pdf, applied, unplaced, highlights = (
            result.pdf,
            result.applied_ids,
            result.fallback_ids,
            result.highlights,
        )
    except Exception:  # noqa: BLE001 - keep the original rather than fail
        logger.warning(
            "[job-resume-pdf] in-place edit failed; keeping the original",
            exc_info=True,
        )
        pdf, applied, highlights = data, [], []
        unplaced = [str(change.get("change_id")) for change in changes]
    _write_atomic(destination, pdf)
    if unplaced:
        logger.info(
            "[job-resume-pdf] applied=%d in place, unplaced=%d",
            len(applied),
            len(unplaced),
        )
    return JobResumeRender(destination, applied, unplaced, highlights)


__all__ = ["JobResumeRender", "PdfEditError", "render_job_resume_pdf"]

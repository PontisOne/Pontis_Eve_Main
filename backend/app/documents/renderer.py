"""Deployment-backed DOCX to PDF rendering via LibreOffice headless."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


class DocxRenderError(RuntimeError):
    """LibreOffice could not render a DOCX artifact."""


def _libreoffice_binary() -> str:
    return os.environ.get("LIBREOFFICE_BIN", "soffice")


def render_docx_to_pdf(source: Path, destination: Path, *, timeout: float = 45) -> Path:
    if source.suffix.casefold() != ".docx" or not source.is_file():
        raise DocxRenderError("A readable DOCX artifact is required.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="eve-docx-render-") as temp_dir:
        input_path = Path(temp_dir) / source.name
        shutil.copy2(source, input_path)
        try:
            completed = subprocess.run(
                [_libreoffice_binary(), "--headless", "--convert-to", "pdf", "--outdir", temp_dir, str(input_path)],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DocxRenderError("DOCX preview rendering is unavailable or timed out.") from exc
        if completed.returncode != 0:
            raise DocxRenderError("LibreOffice could not render the DOCX preview.")
        rendered = Path(temp_dir) / f"{source.stem}.pdf"
        if not rendered.is_file() or rendered.stat().st_size < 16 or rendered.read_bytes()[:4] != b"%PDF":
            raise DocxRenderError("LibreOffice returned an invalid PDF preview.")
        temporary = destination.with_name(f".{destination.name}.tmp")
        shutil.copy2(rendered, temporary)
        temporary.replace(destination)
    return destination

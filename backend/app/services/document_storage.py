from __future__ import annotations

import mimetypes
import re
from pathlib import Path
from typing import Any


def candidate_storage_dir(docs_dir: Path, candidate_id: str) -> Path:
    return (docs_dir / candidate_id).resolve()


def document_media_type(path: Path) -> str:
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def resolve_candidate_document_path(
    docs_dir: Path, candidate_id: str, document_type: str, stored_reference: Any
) -> Path | None:
    """Resolve a document reference inside the configured persistent volume.

    Database rows created before a deployment may contain an absolute path from
    the previous container/host.  That path is metadata, not an authority: a
    candidate document may only be served from that candidate's directory in
    ``EVE_DOCS_DIR``.  Rebuilding the final component under the current volume
    keeps those rows portable across mount-path changes without ever consulting
    the upload machine's filesystem.
    """
    if document_type not in {
        "resume",
        "certificates",
        "application_resumes",
    } or not isinstance(stored_reference, str):
        return None
    reference = stored_reference.strip()
    if not reference:
        return None
    root = (candidate_storage_dir(docs_dir, candidate_id) / document_type).resolve()
    try:
        stored_path = Path(reference).resolve()
        stored_path.relative_to(root)
        return stored_path
    except (OSError, ValueError):
        pass

    # Legacy absolute paths are portable by their generated storage key (the
    # basename), not by their old machine-specific parent path. Split both
    # separator styles: pathlib treats Windows paths as one filename on Linux.
    filename = re.split(r"[\\\\/]", reference.rstrip("\\/"))[-1]
    if not filename or filename in {".", ".."}:
        return None
    candidate = (root / filename).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate

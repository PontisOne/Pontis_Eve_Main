"""Shared filesystem ownership for candidate documents and photos."""

from __future__ import annotations

import logging
import mimetypes
import os
import re
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app.config import ROOT_DIR

logger = logging.getLogger(__name__)

# Deployments should set EVE_DOCS_DIR to a mounted/persistent document volume.
# Keep the development default outside the OS temporary directory as well: the
# database stores references to files in this directory for later viewing.
DOCS_DIR = Path(os.environ.get("EVE_DOCS_DIR", str(ROOT_DIR / "data" / "documents")))
DOCS_DIR.mkdir(parents=True, exist_ok=True)

MAX_PROFILE_PHOTO_BYTES = 5 * 1024 * 1024
ALLOWED_PROFILE_PHOTO_CONTENT_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


def candidate_storage_dir(docs_dir: Path, candidate_id: str) -> Path:
    return (docs_dir / candidate_id).resolve()


def resolve_candidate_document_path(
    docs_dir: Path,
    candidate_id: str,
    document_type: str,
    stored_reference: Any,
) -> Path | None:
    """Resolve a candidate document safely beneath the current storage root."""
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


def document_media_type(path: Path) -> str:
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def candidate_photo_dir(docs_dir: Path, candidate_id: str) -> Path:
    return (docs_dir / candidate_id / "photo").resolve()


def photo_view_url(candidate_id: str, cache_key: str | None = None) -> str:
    url = f"/api/candidate/{candidate_id}/photo/view"
    if cache_key:
        return f"{url}?rev={cache_key}"
    return url


def resolve_candidate_photo_path(
    docs_dir: Path, candidate_id: str, file_path: Any
) -> Path | None:
    if not isinstance(file_path, str) or not file_path.strip():
        return None
    try:
        resolved = Path(file_path).resolve()
    except Exception:
        return None
    photo_dir = candidate_photo_dir(docs_dir, candidate_id)
    try:
        resolved.relative_to(photo_dir)
    except Exception:
        return None
    return resolved


async def delete_candidate_photo(
    docs_dir: Path, candidate_id: str, file_path: Any = None
) -> None:
    resolved = resolve_candidate_photo_path(docs_dir, candidate_id, file_path)
    if resolved and resolved.exists():
        try:
            resolved.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("Could not delete candidate photo %s: %s", resolved, exc)


def validate_candidate_photo_upload(content_type: str, file_bytes: bytes) -> str:
    normalized = (content_type or "").lower().strip()
    if normalized not in ALLOWED_PROFILE_PHOTO_CONTENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=(
                "Unsupported image type. Please upload a JPG, JPEG, PNG, or WEBP image."
            ),
        )
    if len(file_bytes) > MAX_PROFILE_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail="Image must be smaller than 5 MB.")
    return ALLOWED_PROFILE_PHOTO_CONTENT_TYPES[normalized]


def restore_candidate_photo(
    docs_dir: Path, candidate_id: str, raw_data: dict
) -> Path | None:
    """Restore a persisted photo when ephemeral local document storage changed."""
    import base64

    encoded = raw_data.get("photo_content_base64")
    destination = resolve_candidate_photo_path(
        docs_dir, candidate_id, raw_data.get("photo_file_path")
    )
    if not isinstance(encoded, str) or not encoded or not destination:
        return None
    try:
        content = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError):
        logger.warning(
            "[candidate-photo] candidate=%s invalid persisted photo content",
            candidate_id,
        )
        return None
    if not content or len(content) > MAX_PROFILE_PHOTO_BYTES:
        logger.warning(
            "[candidate-photo] candidate=%s invalid persisted photo size=%s",
            candidate_id,
            len(content),
        )
        return None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
    except OSError as exc:
        logger.warning(
            "[candidate-photo] candidate=%s could not restore path=%s: %s",
            candidate_id,
            destination,
            exc,
        )
        return None
    logger.info(
        "[candidate-photo] candidate=%s restored path=%s bytes=%d",
        candidate_id,
        destination,
        len(content),
    )
    return destination

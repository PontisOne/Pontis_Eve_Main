"""Candidate-owned document and profile-photo filesystem operations."""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class CandidateDocumentDependencies:
    docs_dir: Callable[[], Path]
    clean_text: Callable[[Any], str]
    max_photo_bytes: Callable[[], int]
    allowed_photo_types: Callable[[], dict[str, str]]
    logger: logging.Logger
    http_exception: Callable[..., Exception]


@dataclass(frozen=True)
class ApplicationResumeDependencies:
    candidate_storage_dir: Callable[[str], Path]
    application_resume_storage_key: Callable[[str, str], str]
    resolve_candidate_document_path: Callable[[str, str, Any], Path | None]


def resolve_application_resume_storage_key(
    candidate_id: str,
    storage_key: Any,
    dependencies: ApplicationResumeDependencies,
) -> Path | None:
    """Resolve a candidate-relative application-resume key safely."""
    if not isinstance(storage_key, str) or not storage_key.strip():
        return None
    if storage_key.startswith(("/", "\\")) or re.match(
        r"^[A-Za-z]:[\\\\/]", storage_key
    ):
        return None
    parts = [part for part in re.split(r"[\\\\/]+", storage_key.strip()) if part]
    if not parts or any(part in {".", ".."} for part in parts):
        return None
    if parts[0] == "application_resumes":
        parts = parts[1:]
    if not parts:
        return None
    root = (dependencies.candidate_storage_dir(candidate_id) / "application_resumes").resolve()
    path = root.joinpath(*parts).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    return path


def resolve_application_resume_path(candidate_id: str, storage_key: Any, *, recommendation_id: str | None = None, resume_id: str | None = None, filename: str | None = None, recover_legacy: bool = False, diagnostics: dict[str, Any] | None = None, dependencies: ApplicationResumeDependencies) -> Path | None:
    root = (dependencies.candidate_storage_dir(candidate_id) / "application_resumes").resolve()
    canonical = dependencies.application_resume_storage_key(recommendation_id, filename) if recommendation_id and filename else None
    if diagnostics is not None:
        diagnostics.update({"persistent_root": str(root), "canonical_relative_path": canonical, "legacy_fallbacks": []})

    def resolve_key(key: Any) -> Path | None:
        return resolve_application_resume_storage_key(candidate_id, key, dependencies)

    path = resolve_key(storage_key) or dependencies.resolve_candidate_document_path(candidate_id, "application_resumes", storage_key)
    if path and path.exists():
        if diagnostics is not None:
            diagnostics["selected_path"] = str(path)
        return path
    if not recover_legacy:
        return path
    keys = []
    if recommendation_id and filename:
        keys.append(dependencies.application_resume_storage_key(recommendation_id, filename))
    if recommendation_id:
        keys.append(f"{recommendation_id}.pdf")
    if resume_id and filename:
        keys.append(dependencies.application_resume_storage_key(resume_id, filename))
    if resume_id:
        keys.append(f"{resume_id}.pdf")
    for key in keys:
        recovered = resolve_key(key)
        if diagnostics is not None:
            diagnostics["legacy_fallbacks"].append(str(recovered) if recovered else f"invalid:{key}")
        if recovered and recovered.exists() and recovered.is_file():
            if diagnostics is not None:
                diagnostics["selected_path"] = str(recovered)
            return recovered
    if diagnostics is not None:
        diagnostics["selected_path"] = str(path) if path else None
    return path


def candidate_photo_dir(candidate_id: str, dependencies: CandidateDocumentDependencies) -> Path:
    return (dependencies.docs_dir() / candidate_id / "photo").resolve()


def photo_view_url(candidate_id: str, cache_key: str | None = None) -> str:
    url = f"/api/candidate/{candidate_id}/photo/view"
    return f"{url}?rev={cache_key}" if cache_key else url


def resolve_candidate_photo_path(candidate_id: str, file_path: Any, dependencies: CandidateDocumentDependencies) -> Path | None:
    if not isinstance(file_path, str) or not file_path.strip():
        return None
    try:
        resolved = Path(file_path).resolve()
        resolved.relative_to(candidate_photo_dir(candidate_id, dependencies))
    except Exception:
        return None
    return resolved


async def delete_candidate_photo(candidate_id: str, file_path: Any, dependencies: CandidateDocumentDependencies) -> None:
    resolved = resolve_candidate_photo_path(candidate_id, file_path, dependencies)
    if resolved and resolved.exists():
        try:
            resolved.unlink(missing_ok=True)
        except Exception as exc:
            dependencies.logger.warning("Could not delete candidate photo %s: %s", resolved, exc)


def validate_candidate_photo_upload(content_type: str, file_bytes: bytes, dependencies: CandidateDocumentDependencies) -> str:
    normalized = (content_type or "").lower().strip()
    allowed = dependencies.allowed_photo_types()
    if normalized not in allowed:
        raise dependencies.http_exception(status_code=400, detail="Unsupported image type. Please upload a JPG, JPEG, PNG, or WEBP image.")
    if len(file_bytes) > dependencies.max_photo_bytes():
        raise dependencies.http_exception(status_code=400, detail="Image must be smaller than 5 MB.")
    return allowed[normalized]


def candidate_photo_url(candidate: dict, raw_data: dict, dependencies: CandidateDocumentDependencies) -> str | None:
    candidate_id = str(candidate.get("id") or candidate.get("candidate_id") or "")
    if not candidate_id:
        return dependencies.clean_text(candidate.get("photo_url")) or None
    stored_url = raw_data.get("photo_url")
    if dependencies.clean_text(stored_url):
        return stored_url
    profile_url = candidate.get("photo_url")
    if dependencies.clean_text(profile_url):
        return profile_url
    if resolve_candidate_photo_path(candidate_id, raw_data.get("photo_file_path"), dependencies):
        return photo_view_url(candidate_id, raw_data.get("photo_version"))
    return None


def restore_candidate_photo(candidate_id: str, raw_data: dict, dependencies: CandidateDocumentDependencies) -> Path | None:
    encoded = raw_data.get("photo_content_base64")
    destination = resolve_candidate_photo_path(candidate_id, raw_data.get("photo_file_path"), dependencies)
    if not isinstance(encoded, str) or not encoded or not destination:
        return None
    try:
        content = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError):
        dependencies.logger.warning("[candidate-photo] candidate=%s invalid persisted photo content", candidate_id)
        return None
    if not content or len(content) > dependencies.max_photo_bytes():
        dependencies.logger.warning("[candidate-photo] candidate=%s invalid persisted photo size=%s", candidate_id, len(content))
        return None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
        dependencies.logger.info("[candidate-photo] candidate=%s restored path=%s bytes=%d", candidate_id, destination, len(content))
        return destination
    except OSError as exc:
        dependencies.logger.warning("[candidate-photo] candidate=%s restore failed: %s", candidate_id, exc)
        return None

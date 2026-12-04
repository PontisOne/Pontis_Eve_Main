from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import text

logger = logging.getLogger(__name__)


def application_resume_filename(company_name: str, candidate_name: str) -> str:
    """Build the stable, human-readable application resume filename."""
    def part(value: str) -> str:
        value = re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")
        return value or "unknown"
    return f"{part(company_name)}_{part(candidate_name)}.pdf"


def application_resume_storage_key(recommendation_id: str, filename: str) -> str:
    """Return the candidate-relative application resume storage key."""
    return f"application_resumes/{recommendation_id}/{filename}"


@dataclass(frozen=True)
class ResumeManagementDependencies:
    session_local: Callable[..., Any]
    parse_raw_data: Callable[[Any], dict]
    resolve_document_path: Callable[[str, str, Any], Path | None]
    candidate_storage_dir: Callable[[str], Path]
    document_media_type: Callable[[Path], str]
    read_pdf_text: Callable[[bytes], tuple[str, bool]]
    parse_resume: Callable[..., Any]
    upsert_candidate: Callable[..., Any]
    load_candidate_certificates: Callable[[str], Any]
    normalize_frontend: Callable[[dict], dict]
    get_candidate_row: Callable[[str], Any]
    profile_cache: Callable[..., Any]
    http_exception: Callable[..., Exception]
    is_candidate_resume_path: Callable[[str, Path | None], bool]
    backfill_skill_evidence: Callable[[dict, dict], dict]
    normalize_skills: Callable[..., list]
    pdf_filename: Callable[[str, str], str]
    pdf_safe_text: Callable[[Any], str]


async def list_candidate_documents(
    candidate_id: str, dependencies: ResumeManagementDependencies
) -> dict:
    async with dependencies.session_local() as db:
        resume_row = await db.execute(
            text(
                "SELECT source_filename, resume_fingerprint FROM "
                "internal_candidate_resumes WHERE candidate_id = :cid ORDER BY "
                "created_at DESC LIMIT 1"
            ),
            {"cid": candidate_id},
        )
        resume = resume_row.fetchone()
        certs_rows = await db.execute(
            text(
                "SELECT id, file_name FROM candidate_certificates WHERE candidate_id "
                "= :cid ORDER BY created_at ASC"
            ),
            {"cid": candidate_id},
        )
        certs = certs_rows.fetchall()
        application_rows = await db.execute(
            text(
                "SELECT id, file_name, company_name, recommendation_id FROM "
                "candidate_application_resumes WHERE candidate_id = :cid ORDER BY "
                "created_at DESC"
            ),
            {"cid": candidate_id},
        )
        application_resumes = application_rows.fetchall()
    return {
        "resume": {"filename": resume[0], "fingerprint": resume[1]} if resume else None,
        "certificates": [{"id": str(row[0]), "filename": row[1]} for row in certs],
        "application_resumes": [
            {
                "id": str(row[0]),
                "filename": row[1],
                "company": row[2],
                "recommendation_id": str(row[3]),
            }
            for row in application_resumes
        ],
    }


async def resolve_resume_document(
    candidate_id: str,
    persisted_path: Any,
    dependencies: ResumeManagementDependencies,
) -> tuple[str, Path]:
    async with dependencies.session_local() as db:
        result = await db.execute(
            text(
                "SELECT source_filename, source_path FROM internal_candidate_resumes "
                "WHERE candidate_id = :cid ORDER BY created_at DESC LIMIT 1"
            ),
            {"cid": candidate_id},
        )
        row = result.fetchone()
    if not row:
        raise dependencies.http_exception(status_code=404, detail="No resume found.")
    filename = row[0]
    file_path = dependencies.resolve_document_path(candidate_id, "resume", row[1])
    if not file_path or not file_path.exists():
        file_path = dependencies.resolve_document_path(
            candidate_id, "resume", persisted_path
        )
    if not file_path or not file_path.exists():
        raise dependencies.http_exception(
            status_code=404,
            detail="Resume file is referenced in your profile but is unavailable in document storage.",
        )
    return filename, file_path


async def resolve_application_resume(
    candidate_id: str,
    resume_id: str,
    resolve_application_path: Callable[..., Path | None],
    dependencies: ResumeManagementDependencies,
) -> tuple[str, Path]:
    async with dependencies.session_local() as db:
        result = await db.execute(
            text(
                "SELECT file_name, file_path, recommendation_id, company_name FROM "
                "candidate_application_resumes WHERE id = :id AND candidate_id = :cid "
                "LIMIT 1"
            ),
            {"id": resume_id, "cid": candidate_id},
        )
        row = result.fetchone()
    if not row:
        raise dependencies.http_exception(
            status_code=404, detail="Application resume not found."
        )
    filename, storage_key, recommendation_id = row[0], row[1], str(row[2])
    path = resolve_application_path(
        candidate_id,
        storage_key,
        recommendation_id=recommendation_id,
        resume_id=resume_id,
        filename=filename,
        recover_legacy=True,
    )
    if not path or not path.exists():
        raise dependencies.http_exception(
            status_code=404, detail="Application resume file is not available."
        )
    return filename, path


async def delete_candidate_resume(
    candidate_id: str, dependencies: ResumeManagementDependencies
) -> dict:
    async with dependencies.session_local() as db:
        result = await db.execute(
            text(
                "SELECT id, source_path FROM internal_candidate_resumes WHERE "
                "candidate_id = :cid ORDER BY created_at DESC LIMIT 1"
            ),
            {"cid": candidate_id},
        )
        row = result.fetchone()
    if not row:
        raise dependencies.http_exception(status_code=404, detail="No resume found.")
    resume_id, source_path = row[0], row[1]
    async with dependencies.session_local() as db:
        await db.execute(
            text(
                "DELETE FROM internal_candidate_resumes WHERE id = :rid AND "
                "candidate_id = :cid"
            ),
            {"rid": resume_id, "cid": candidate_id},
        )
        await db.commit()
    await dependencies.profile_cache().invalidate(candidate_id)
    stored_file_path = dependencies.resolve_document_path(
        candidate_id, "resume", source_path
    )
    if stored_file_path:
        try:
            stored_file_path.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("Could not delete resume file %s: %s", source_path, exc)
    return {"status": "deleted"}


async def verify_resume_identity(
    candidate_id: str,
    file_bytes: bytes,
    dependencies: ResumeManagementDependencies,
) -> dict:
    resume_text, _ = dependencies.read_pdf_text(file_bytes)
    if len(resume_text.strip()) < 50:
        raise dependencies.http_exception(
            status_code=400, detail="Resume appears empty or unreadable."
        )
    parsed = await dependencies.parse_resume(
        resume_text,
        candidate_id=candidate_id,
        endpoint=f"/api/candidate/{candidate_id}/resume/verify",
    )
    return {"name": parsed.get("name") or "", "email": parsed.get("email") or ""}


async def replace_candidate_resume(
    candidate_id: str,
    file_bytes: bytes,
    filename: str,
    dependencies: ResumeManagementDependencies,
) -> dict:
    resume_text, _ = dependencies.read_pdf_text(file_bytes)
    if len(resume_text.strip()) < 50:
        raise dependencies.http_exception(
            status_code=400, detail="Resume appears empty or unreadable."
        )
    parsed = await dependencies.parse_resume(
        resume_text,
        candidate_id=candidate_id,
        endpoint=f"/api/candidate/{candidate_id}/resume/replace",
    )
    fingerprint = hashlib.sha256(file_bytes).hexdigest()
    await dependencies.upsert_candidate(
        parsed,
        fingerprint,
        file_bytes,
        filename or "resume.pdf",
        resume_text=resume_text,
        existing_id=candidate_id,
    )
    profile_row = {**parsed, "id": candidate_id}
    profile_row["candidate_certificates"] = await dependencies.load_candidate_certificates(
        candidate_id
    )
    return {
        "status": "replaced",
        "filename": filename,
        "profile": dependencies.normalize_frontend(profile_row),
    }


async def upload_certificate(
    candidate_id: str,
    filename: str,
    file_bytes: bytes,
    dependencies: ResumeManagementDependencies,
) -> dict:
    dest_dir = dependencies.candidate_storage_dir(candidate_id) / "certificates"
    dest_dir.mkdir(parents=True, exist_ok=True)
    ext = Path(filename or "cert").suffix
    dest_path = dest_dir / f"{uuid.uuid4()}{ext}"
    dest_path.write_bytes(file_bytes)
    cert_id = str(uuid.uuid4())
    async with dependencies.session_local() as db:
        await db.execute(
            text(
                "INSERT INTO candidate_certificates (id, candidate_id, file_name, "
                "file_path, created_at) VALUES (:id, :cid, :fn, :fp, now())"
            ),
            {"id": cert_id, "cid": candidate_id, "fn": filename, "fp": dest_path.name},
        )
        await db.commit()
    return {"id": cert_id, "filename": filename}


async def resolve_certificate(
    candidate_id: str,
    cert_id: str,
    dependencies: ResumeManagementDependencies,
) -> tuple[str, Path]:
    async with dependencies.session_local() as db:
        result = await db.execute(
            text(
                "SELECT file_name, file_path FROM candidate_certificates WHERE id = "
                ":cid AND candidate_id = :owner LIMIT 1"
            ),
            {"cid": cert_id, "owner": candidate_id},
        )
        row = result.fetchone()
    if not row:
        raise dependencies.http_exception(status_code=404, detail="Certificate not found.")
    filename, path = row[0], dependencies.resolve_document_path(
        candidate_id, "certificates", row[1]
    )
    if not path or not path.exists():
        raise dependencies.http_exception(
            status_code=404, detail="Certificate file not available."
        )
    return filename, path


async def delete_certificate(
    candidate_id: str, cert_id: str, dependencies: ResumeManagementDependencies
) -> dict:
    async with dependencies.session_local() as db:
        result = await db.execute(
            text(
                "SELECT file_path FROM candidate_certificates WHERE id = :cid AND "
                "candidate_id = :owner LIMIT 1"
            ),
            {"cid": cert_id, "owner": candidate_id},
        )
        row = result.fetchone()
    if not row:
        raise dependencies.http_exception(status_code=404, detail="Certificate not found.")
    async with dependencies.session_local() as db:
        await db.execute(
            text(
                "DELETE FROM candidate_certificates WHERE id = :cid AND candidate_id "
                "= :owner"
            ),
            {"cid": cert_id, "owner": candidate_id},
        )
        await db.commit()
    path = dependencies.resolve_document_path(candidate_id, "certificates", row[0])
    if path:
        try:
            path.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("Could not delete certificate file %s: %s", row[0], exc)
    return {"status": "deleted"}


async def replace_certificate(
    candidate_id: str,
    cert_id: str,
    filename: str,
    file_bytes: bytes,
    dependencies: ResumeManagementDependencies,
) -> dict:
    async with dependencies.session_local() as db:
        result = await db.execute(
            text(
                "SELECT file_path FROM candidate_certificates WHERE id = :cid AND "
                "candidate_id = :owner LIMIT 1"
            ),
            {"cid": cert_id, "owner": candidate_id},
        )
        row = result.fetchone()
    if not row:
        raise dependencies.http_exception(status_code=404, detail="Certificate not found.")

    old_path = dependencies.resolve_document_path(candidate_id, "certificates", row[0])
    if old_path and old_path.exists():
        old_path.unlink(missing_ok=True)

    dest_dir = dependencies.candidate_storage_dir(candidate_id) / "certificates"
    dest_dir.mkdir(parents=True, exist_ok=True)
    ext = Path(filename or "cert").suffix
    dest_path = dest_dir / f"{uuid.uuid4()}{ext}"
    dest_path.write_bytes(file_bytes)

    async with dependencies.session_local() as db:
        await db.execute(
            text(
                "UPDATE candidate_certificates SET file_name=:fn, file_path=:fp "
                "WHERE id=:cid AND candidate_id=:owner"
            ),
            {"fn": filename, "fp": dest_path.name, "cid": cert_id, "owner": candidate_id},
        )
        await db.commit()
    return {"id": cert_id, "filename": filename}


async def updated_resume_download(
    candidate_id: str,
    candidate: dict,
    dependencies: ResumeManagementDependencies,
) -> tuple[Path, str]:
    raw_data = dependencies.parse_raw_data(candidate.get("raw_data"))
    stored_path = raw_data.get("updated_resume_file_path")
    file_path = Path(stored_path).resolve() if isinstance(stored_path, str) and stored_path else None
    if not dependencies.is_candidate_resume_path(candidate_id, file_path) or not file_path.exists():
        raise dependencies.http_exception(status_code=404, detail="Updated resume PDF not found.")
    backfilled_raw = dependencies.backfill_skill_evidence(candidate, raw_data)
    normalized_skills = dependencies.normalize_skills(candidate.get("skills") or [])
    if backfilled_raw != raw_data or normalized_skills != (candidate.get("skills") or []):
        async with dependencies.session_local() as db:
            await db.execute(
                text(
                    "UPDATE candidates SET skills = CAST(:skills AS jsonb), raw_data = "
                    "CAST(:raw_data AS jsonb), updated_at = now() WHERE id = :cid"
                ),
                {
                    "skills": json.dumps(normalized_skills),
                    "raw_data": json.dumps(backfilled_raw),
                    "cid": candidate_id,
                },
            )
            await db.commit()
    filename = dependencies.pdf_filename(
        dependencies.pdf_safe_text(candidate.get("name")) or f"candidate_{candidate_id}",
        candidate_id,
    )
    return file_path, filename

"""Photo and candidate-document HTTP routes.

The router receives application services explicitly so storage ownership does
not depend on importing the FastAPI composition module.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from sqlalchemy import text

from app.profile import change_log
from app.storage.documents import (
    CERTIFICATE_EXTENSIONS,
    MAX_CERTIFICATE_BYTES,
    read_upload_limited,
    store_certificate_file,
    validate_replacement_upload,
)
from app.storage.paths import (
    MAX_PROFILE_PHOTO_BYTES,
    candidate_photo_dir,
    delete_candidate_photo,
    document_media_type,
    photo_view_url,
    resolve_candidate_document_path,
    resolve_candidate_photo_path,
    restore_candidate_photo,
    validate_candidate_photo_upload,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")


@dataclass(frozen=True)
class StorageRouteDependencies:
    session_local: Any
    profile_cache: Any
    docs_dir: Path
    get_candidate_row: Callable[[str], Awaitable[dict]]
    authorize_candidate: Callable[[str, str | None], None]
    verify_candidate_session: Callable[[str, str], None]
    get_bearer_token: Callable[[str | None], str]
    parse_raw_data: Callable[[Any], dict]
    resolve_application_resume_path: Callable[..., Path | None]
    verify_document_view_session: Callable[[str, str | None, str | None], None]


_dependencies: StorageRouteDependencies | None = None


def configure_dependencies(dependencies: StorageRouteDependencies) -> None:
    global _dependencies
    _dependencies = dependencies


def _deps() -> StorageRouteDependencies:
    if _dependencies is None:
        raise RuntimeError("Storage route dependencies are not configured.")
    return _dependencies


@router.post("/candidate/{candidate_id}/photo")
async def upload_profile_photo(
    candidate_id: str,
    file: UploadFile = File(...),  # noqa: B008
    authorization: str | None = Header(default=None),
):
    deps = _deps()
    deps.authorize_candidate(candidate_id, authorization)
    existing = await deps.get_candidate_row(candidate_id)
    canonical_candidate_id = str(
        existing.get("id") or existing.get("candidate_id") or candidate_id
    )
    file_bytes = await read_upload_limited(file, MAX_PROFILE_PHOTO_BYTES)
    ext = validate_candidate_photo_upload(file.content_type or "", file_bytes)
    photo_version = uuid.uuid4().hex

    dest_dir = candidate_photo_dir(deps.docs_dir, canonical_candidate_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / f"{photo_version}{ext}"

    raw_data = deps.parse_raw_data(existing.get("raw_data"))
    old_path = raw_data.get("photo_file_path")
    previous_photo_path = resolve_candidate_photo_path(
        deps.docs_dir, canonical_candidate_id, old_path
    )

    try:
        dest_path.write_bytes(file_bytes)
        raw_data["photo_url"] = photo_view_url(canonical_candidate_id, photo_version)
        raw_data["photo_file_path"] = str(dest_path)
        raw_data["photo_version"] = photo_version
        raw_data["photo_content_base64"] = base64.b64encode(file_bytes).decode("ascii")
        async with deps.session_local() as db:
            await db.execute(
                text(
                    "UPDATE candidates SET raw_data = CAST(:rd AS jsonb), updated_at = "
                    "now() WHERE id = :cid"
                ),
                {"rd": json.dumps(raw_data), "cid": canonical_candidate_id},
            )
            await db.commit()
        await deps.profile_cache.invalidate(canonical_candidate_id)
        logger.info(
            "[candidate-photo] candidate=%s persisted_path=%s exists=%s bytes=%d version=%s",
            canonical_candidate_id,
            dest_path,
            dest_path.exists(),
            len(file_bytes),
            photo_version,
        )
    except Exception:
        try:
            dest_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise

    if previous_photo_path and previous_photo_path != dest_path:
        await delete_candidate_photo(
            deps.docs_dir, canonical_candidate_id, str(previous_photo_path)
        )
    return {"photo_url": raw_data["photo_url"]}


@router.get("/candidate/{candidate_id}/photo/view")
async def view_profile_photo(
    candidate_id: str,
    authorization: str | None = Header(default=None),
):
    deps = _deps()
    deps.authorize_candidate(candidate_id, authorization)
    existing = await deps.get_candidate_row(candidate_id)
    canonical_candidate_id = str(
        existing.get("id") or existing.get("candidate_id") or candidate_id
    )
    raw_data = deps.parse_raw_data(existing.get("raw_data"))
    file_path = resolve_candidate_photo_path(
        deps.docs_dir, canonical_candidate_id, raw_data.get("photo_file_path")
    )
    logger.info(
        "[candidate-photo] candidate=%s persisted_path=%s resolved_path=%s exists=%s",
        canonical_candidate_id,
        raw_data.get("photo_file_path"),
        file_path,
        bool(file_path and file_path.exists()),
    )
    if file_path and not file_path.exists():
        file_path = restore_candidate_photo(deps.docs_dir, canonical_candidate_id, raw_data)
    if not file_path or not file_path.exists():
        raise HTTPException(status_code=404, detail="No profile photo.")
    media_type = {
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "webp": "image/webp",
        "gif": "image/gif",
    }.get(Path(file_path).suffix.lower().lstrip("."), "image/jpeg")
    return FileResponse(
        file_path,
        media_type=media_type,
        headers={"Cache-Control": "no-store, max-age=0, must-revalidate"},
    )


@router.delete("/candidate/{candidate_id}/photo")
async def delete_profile_photo(
    candidate_id: str,
    authorization: str | None = Header(default=None),
):
    deps = _deps()
    deps.authorize_candidate(candidate_id, authorization)
    existing = await deps.get_candidate_row(candidate_id)
    raw_data = deps.parse_raw_data(existing.get("raw_data"))
    photo_path = raw_data.get("photo_file_path")
    raw_data.pop("photo_url", None)
    raw_data.pop("photo_file_path", None)
    raw_data.pop("photo_version", None)
    raw_data.pop("photo_content_base64", None)

    async with deps.session_local() as db:
        await db.execute(
            text(
                "UPDATE candidates SET raw_data = CAST(:rd AS jsonb), updated_at = "
                "now() WHERE id = :cid"
            ),
            {"rd": json.dumps(raw_data), "cid": candidate_id},
        )
        await db.commit()
    await deps.profile_cache.invalidate(candidate_id)
    await delete_candidate_photo(deps.docs_dir, candidate_id, photo_path)
    return {"photo_url": None, "status": "deleted"}


@router.get("/candidate/{candidate_id}/documents")
async def get_candidate_documents(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    deps = _deps()
    deps.verify_candidate_session(
        deps.get_bearer_token(authorization), candidate_id
    )
    await deps.get_candidate_row(candidate_id)
    async with deps.session_local() as db:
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
                "SELECT id, file_name, company_name, recommendation_id, created_at FROM "
                "candidate_application_resumes WHERE candidate_id = :cid ORDER BY "
                "created_at DESC"
            ),
            {"cid": candidate_id},
        )
        application_resumes = application_rows.fetchall()
    return {
        "resume": {"filename": resume[0], "fingerprint": resume[1]} if resume else None,
        "certificates": [{"id": str(r[0]), "filename": r[1]} for r in certs],
        "application_resumes": [
            {
                "id": str(r[0]),
                "filename": r[1],
                "company": r[2],
                "recommendation_id": str(r[3]),
                **(
                    {
                        "created_at": r[4].isoformat() if r[4] else None,
                        "document_type": "company_resume",
                    }
                    if len(r) > 4
                    else {}
                ),
            }
            for r in application_resumes
        ],
    }


@router.get("/candidate/{candidate_id}/resume/view")
@router.post("/candidate/{candidate_id}/resume/view")
async def view_resume(
    candidate_id: str,
    download: bool = False,
    authorization: str | None = Header(default=None),
    candidate_token: str | None = Form(default=None),
):
    deps = _deps()
    deps.verify_candidate_session(
        deps.get_bearer_token(authorization) or (candidate_token or ""), candidate_id
    )
    candidate = await deps.get_candidate_row(candidate_id)
    async with deps.session_local() as db:
        row = await db.execute(
            text(
                "SELECT source_filename, source_path FROM internal_candidate_resumes "
                "WHERE candidate_id = :cid ORDER BY created_at DESC LIMIT 1"
            ),
            {"cid": candidate_id},
        )
        result = row.fetchone()
    if not result:
        raise HTTPException(status_code=404, detail="No resume found.")
    filename = result[0]
    file_path = resolve_candidate_document_path(
        deps.docs_dir, candidate_id, "resume", result[1]
    )
    if not file_path or not file_path.exists():
        file_path = resolve_candidate_document_path(
            deps.docs_dir, candidate_id, "resume", candidate.get("resume_file_path")
        )
    if not file_path or not file_path.exists():
        # Document storage can be unavailable after an ephemeral deployment
        # restart even though the candidate/profile row remains intact. Keep
        # preview usable by rendering the persisted profile as a PDF rather
        # than returning a blank preview to the candidate.
        from app.pdf.profile import _build_candidate_profile_pdf

        parsed = deps.parse_raw_data(candidate.get("parsed_resume_json"))
        raw_data = deps.parse_raw_data(candidate.get("raw_data"))
        if not any(
            candidate.get(field) or parsed.get(field) or raw_data.get(field)
            for field in ("name", "headline", "summary", "bio", "skills", "work_experience", "education")
        ):
            raise HTTPException(
                status_code=404,
                detail="Resume file is referenced in your profile but is unavailable in document storage.",
            )
        profile = {
            **parsed,
            "name": candidate.get("name") or parsed.get("name"),
            "headline": candidate.get("headline") or parsed.get("headline"),
            "bio": candidate.get("bio") or candidate.get("summary") or parsed.get("summary"),
            "skills": candidate.get("skills") or parsed.get("skills") or [],
            "work_experience": candidate.get("work_experience") or parsed.get("work_experience") or [],
            "education": candidate.get("education") or parsed.get("education") or [],
            "certifications": candidate.get("certifications") or parsed.get("certifications") or raw_data.get("certifications") or [],
        }
        content = await asyncio.to_thread(_build_candidate_profile_pdf, profile)
        return Response(
            content=content,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{filename}"'},
        )
    disposition = "attachment" if download else "inline"
    return FileResponse(
        str(file_path),
        media_type=document_media_type(file_path),
        filename=filename,
        headers={"Content-Disposition": f'{disposition}; filename="{filename}"'},
    )


@router.get("/candidate/{candidate_id}/application-resumes/{resume_id}/view")
@router.post("/candidate/{candidate_id}/application-resumes/{resume_id}/view")
async def view_application_resume(
    candidate_id: str,
    resume_id: str,
    download: bool = False,
    authorization: str | None = Header(default=None),
    candidate_token: str | None = Form(default=None),
):
    deps = _deps()
    deps.verify_candidate_session(
        deps.get_bearer_token(authorization) or (candidate_token or ""), candidate_id
    )
    await deps.get_candidate_row(candidate_id)
    async with deps.session_local() as db:
        row = await db.execute(
            text(
                "SELECT file_name, file_path, recommendation_id, company_name FROM "
                "candidate_application_resumes WHERE id = :id AND candidate_id = :cid "
                "LIMIT 1"
            ),
            {"id": resume_id, "cid": candidate_id},
        )
        result = row.fetchone()
    if not result:
        logger.info(
            "[application-resume-view] candidate_id=%s application_resume_id=%s db_record_exists=false",
            candidate_id,
            resume_id,
        )
        raise HTTPException(status_code=404, detail="Application resume not found.")
    filename, storage_key, recommendation_id = result[0], result[1], str(result[2])
    company_name = str(result[3] or "") if len(result) > 3 else ""
    diagnostics: dict[str, Any] = {}
    path = deps.resolve_application_resume_path(
        candidate_id,
        storage_key,
        recommendation_id=recommendation_id,
        resume_id=resume_id,
        filename=filename,
        recover_legacy=True,
        diagnostics=diagnostics,
    )
    exists = bool(path and path.exists())
    size = path.stat().st_size if exists and path.is_file() else None
    logger.info(
        "[application-resume-view] candidate_id=%s application_resume_id=%s db_record_exists=true db_file_path=%r db_filename=%r recommendation_id=%s company_name=%r canonical_relative_path=%r persistent_root=%s final_absolute_path=%s exists=%s bytes=%s legacy_fallbacks=%s selected_path=%s",
        candidate_id,
        resume_id,
        storage_key,
        filename,
        recommendation_id,
        company_name,
        diagnostics.get("canonical_relative_path"),
        diagnostics.get("persistent_root"),
        path,
        exists,
        size,
        diagnostics.get("legacy_fallbacks", []),
        diagnostics.get("selected_path"),
    )
    if not exists:
        raise HTTPException(status_code=404, detail="Application resume file is not available.")
    disposition = "attachment" if download else "inline"
    return FileResponse(
        str(path),
        media_type="application/pdf",
        filename=filename,
        headers={"Content-Disposition": f'{disposition}; filename="{filename}"'},
    )


@router.post("/candidate/{candidate_id}/certificates/upload")
async def upload_certificate(
    candidate_id: str,
    file: UploadFile = File(...),  # noqa: B008
    authorization: str | None = Header(default=None),
):
    deps = _deps()
    deps.verify_candidate_session(deps.get_bearer_token(authorization), candidate_id)
    await deps.get_candidate_row(candidate_id)
    if not any(
        (file.filename or "").lower().endswith(ext)
        for ext in CERTIFICATE_EXTENSIONS
    ):
        raise HTTPException(status_code=400, detail="Unsupported file type.")

    file_bytes = await read_upload_limited(file, MAX_CERTIFICATE_BYTES)
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Certificate file is empty.")
    dest_path = store_certificate_file(
        deps.docs_dir, candidate_id, file.filename or "cert", file_bytes
    )
    cert_id = str(uuid.uuid4())
    async with deps.session_local() as db:
        await db.execute(
            text(
                "INSERT INTO candidate_certificates (id, candidate_id, file_name, "
                "file_path, created_at) VALUES (:id, :cid, :fn, :fp, now())"
            ),
            {
                "id": cert_id,
                "cid": candidate_id,
                "fn": file.filename,
                "fp": dest_path.name,
            },
        )
        await db.commit()
    await change_log.record(
        deps.session_local,
        candidate_id,
        change_log.DOCUMENTS,
        [change_log.Change(
            field="certificate", before=None, after=file.filename,
            label="Certificate uploaded",
            big_change=f"uploaded the certificate {file.filename}",
        )],
    )
    return {"id": cert_id, "filename": file.filename}


@router.get("/candidate/{candidate_id}/certificates/{cert_id}/view")
@router.post("/candidate/{candidate_id}/certificates/{cert_id}/view")
async def view_certificate(
    candidate_id: str,
    cert_id: str,
    download: bool = False,
    authorization: str | None = Header(default=None),
    candidate_token: str | None = Form(default=None),
):
    deps = _deps()
    deps.verify_document_view_session(candidate_id, authorization, candidate_token)
    await deps.get_candidate_row(candidate_id)
    async with deps.session_local() as db:
        row = await db.execute(
            text(
                "SELECT file_name, file_path FROM candidate_certificates WHERE id = "
                ":cid AND candidate_id = :owner LIMIT 1"
            ),
            {"cid": cert_id, "owner": candidate_id},
        )
        result = row.fetchone()
    if not result:
        raise HTTPException(status_code=404, detail="Certificate not found.")
    filename, file_path = result[0], result[1]
    path = resolve_candidate_document_path(
        deps.docs_dir, candidate_id, "certificates", file_path
    )
    if not path or not path.exists():
        raise HTTPException(status_code=404, detail="Certificate file not available.")
    disposition = "attachment" if download else "inline"
    return FileResponse(
        str(path),
        media_type=document_media_type(path),
        filename=filename,
        headers={"Content-Disposition": f'{disposition}; filename="{filename}"'},
    )


@router.delete("/candidate/{candidate_id}/certificates/{cert_id}")
async def delete_certificate(
    candidate_id: str, cert_id: str, authorization: str | None = Header(default=None)
):
    deps = _deps()
    deps.verify_candidate_session(deps.get_bearer_token(authorization), candidate_id)
    await deps.get_candidate_row(candidate_id)
    async with deps.session_local() as db:
        row = await db.execute(
            text(
                "SELECT file_path, file_name FROM candidate_certificates WHERE id = :cid AND "
                "candidate_id = :owner LIMIT 1"
            ),
            {"cid": cert_id, "owner": candidate_id},
        )
        result = row.fetchone()
    if not result:
        raise HTTPException(status_code=404, detail="Certificate not found.")
    file_path = result[0]
    async with deps.session_local() as db:
        await db.execute(
            text(
                "DELETE FROM candidate_certificates WHERE id = :cid AND candidate_id "
                "= :owner"
            ),
            {"cid": cert_id, "owner": candidate_id},
        )
        await db.commit()
    stored_file_path = resolve_candidate_document_path(
        deps.docs_dir, candidate_id, "certificates", file_path
    )
    if stored_file_path:
        try:
            stored_file_path.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("Could not delete certificate file %s: %s", file_path, exc)
    certificate = result[1] or Path(str(file_path or "certificate")).name
    await change_log.record(
        deps.session_local,
        candidate_id,
        change_log.DOCUMENTS,
        [
            change_log.Change(
                field="certificate",
                before=certificate,
                after=None,
                label="Certificate deleted",
                big_change=change_log.big_change("certificate", certificate, None),
            )
        ],
    )
    return {"status": "deleted"}


@router.post("/candidate/{candidate_id}/certificates/{cert_id}/replace")
async def replace_certificate(
    candidate_id: str,
    cert_id: str,
    file: UploadFile = File(...),  # noqa: B008
    authorization: str | None = Header(default=None),
):
    deps = _deps()
    deps.verify_candidate_session(deps.get_bearer_token(authorization), candidate_id)
    await deps.get_candidate_row(candidate_id)
    async with deps.session_local() as db:
        row = await db.execute(
            text(
                "SELECT file_path, file_name FROM candidate_certificates WHERE id = :cid AND "
                "candidate_id = :owner LIMIT 1"
            ),
            {"cid": cert_id, "owner": candidate_id},
        )
        result = row.fetchone()
    if not result:
        raise HTTPException(status_code=404, detail="Certificate not found.")

    file_bytes = await read_upload_limited(file, MAX_CERTIFICATE_BYTES)
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Certificate file is empty.")
    validate_replacement_upload(file.filename or "certificate.pdf", file.content_type, file_bytes)
    dest_path = store_certificate_file(
        deps.docs_dir, candidate_id, file.filename or "cert", file_bytes
    )
    async with deps.session_local() as db:
        await db.execute(
            text(
                "UPDATE candidate_certificates SET file_name=:fn, file_path=:fp WHERE "
                "id=:cid AND candidate_id=:owner"
            ),
            {
                "fn": file.filename,
                "fp": dest_path.name,
                "cid": cert_id,
                "owner": candidate_id,
            },
        )
        await db.commit()
    old_path = resolve_candidate_document_path(
        deps.docs_dir, candidate_id, "certificates", result[0]
    )
    if old_path and old_path != dest_path:
        old_path.unlink(missing_ok=True)
    await change_log.record(
        deps.session_local,
        candidate_id,
        change_log.DOCUMENTS,
        [change_log.Change(
            field="certificate", before=result[1], after=file.filename,
            label="Certificate replaced",
            big_change=f"replaced the certificate {result[1]} with {file.filename}",
        )],
    )
    return {"id": cert_id, "filename": file.filename}

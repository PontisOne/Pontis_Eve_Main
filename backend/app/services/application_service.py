from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi.responses import FileResponse
from sqlalchemy import text


@dataclass(frozen=True)
class ApplicationDependencies:
    session_local: Callable[..., Any]
    application_filename: Callable[[str, str], str]
    application_storage_key: Callable[[str, str], str]
    application_path: Callable[[str, str, str], Path]
    candidate_storage_dir: Callable[[str], Path]
    candidate_resume_path: Callable[[str, Path | None], bool]
    parse_raw_data: Callable[[Any], dict]
    http_exception: Callable[..., Exception]
    logger: logging.Logger


async def persist_application_resume(
    candidate_id: str,
    recommendation_id: str,
    candidate: dict,
    job: dict,
    dependencies: ApplicationDependencies,
) -> tuple[Path, str]:
    raw_data = dependencies.parse_raw_data(candidate.get("raw_data"))
    source = raw_data.get("updated_resume_file_path")
    source_path = Path(source).resolve() if isinstance(source, str) and source else None
    if (
        not dependencies.candidate_resume_path(candidate_id, source_path)
        or not source_path
        or not source_path.exists()
    ):
        raise dependencies.http_exception(status_code=404, detail="Updated resume PDF not found.")

    company_name = str(job.get("company_name") or "").strip() or "Company"
    filename = dependencies.application_filename(
        company_name, str(candidate.get("name") or "Candidate")
    )
    storage_key = dependencies.application_storage_key(recommendation_id, filename)
    destination = dependencies.application_path(candidate_id, recommendation_id, filename)
    destination.parent.mkdir(parents=True, exist_ok=True)
    generated_pdf = source_path.read_bytes()
    temporary_destination = destination.with_name(
        f".{destination.name}.{uuid.uuid4().hex}.tmp"
    )
    try:
        temporary_destination.write_bytes(generated_pdf)
        os.replace(temporary_destination, destination)
    finally:
        if temporary_destination.exists():
            temporary_destination.unlink()

    dependencies.logger.info(
        "[application-resume-save] candidate_id=%s recommendation_id=%s "
        "company_name=%r generated_pdf_written_to=%s canonical_relative_path=%r "
        "persistent_root=%s final_absolute_path=%s exists_after_write=%s bytes=%s",
        candidate_id,
        recommendation_id,
        company_name,
        destination,
        storage_key,
        (dependencies.candidate_storage_dir(candidate_id) / "application_resumes").resolve(),
        destination,
        destination.exists(),
        destination.stat().st_size if destination.exists() else None,
    )

    async with dependencies.session_local() as db:
        await db.execute(
            text(
                """
                INSERT INTO candidate_application_resumes
                    (candidate_id, recommendation_id, job_id, company_name, file_name, file_path)
                VALUES (:cid, :rid, :jid, :company, :filename, :path)
                ON CONFLICT (candidate_id, recommendation_id) DO UPDATE SET
                    company_name=EXCLUDED.company_name,
                    file_name=EXCLUDED.file_name,
                    file_path=EXCLUDED.file_path,
                    updated_at=now()
                """
            ),
            {
                "cid": candidate_id,
                "rid": recommendation_id,
                "jid": str(job.get("job_id") or "") or None,
                "company": company_name,
                "filename": filename,
                "path": storage_key,
            },
        )
        await db.commit()
    return destination, filename

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import text

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AccountDependencies:
    session_local: Callable[..., Any]
    parse_raw_data: Callable[[Any], dict]
    candidate_storage_dir: Callable[[str], Path]
    profile_cache: Callable[..., Any]


async def delete_candidate(candidate_id: str, candidate: dict, dependencies: AccountDependencies) -> dict:
    candidate_dir = dependencies.candidate_storage_dir(candidate_id)
    raw = dependencies.parse_raw_data(candidate.get("raw_data"))
    paths: set[str] = set()
    photo = raw.get("photo_file_path")
    if isinstance(photo, str) and photo.strip():
        paths.add(photo.strip())
    tables = ["candidate_chat_sessions", "eve_outbound_events", "recruiter_interest_requests", "candidate_activity_feed", "candidate_job_recommendations", "candidate_voice_intakes", "candidate_voice_sessions", "candidate_certificates", "candidate_preferences", "candidate_feedback", "candidate_lifecycle_events", "email_communications", "inbound_email_replies", "internal_candidate_resumes", "interview_evaluations", "interview_sessions", "interviews", "ats_exports", "automation_jobs", "booking_links", "linkedin_attachments", "linkedin_connections", "linkedin_conversations", "linkedin_jobs", "linkedin_messages", "notification_events", "notification_workflow_tokens", "outreach_events", "ranking_explanations", "recruiter_notes", "recruiter_tasks"]
    async with dependencies.session_local() as db:
        certs = await db.execute(text("SELECT file_path FROM candidate_certificates WHERE candidate_id = :cid"), {"cid": candidate_id})
        paths.update(str(row[0]).strip() for row in certs.fetchall() if row[0])
        resumes = await db.execute(text("SELECT source_path FROM internal_candidate_resumes WHERE candidate_id = :cid"), {"cid": candidate_id})
        paths.update(str(row[0]).strip() for row in resumes.fetchall() if row[0])
        for table in tables:
            await db.execute(text(f"DELETE FROM {table} WHERE candidate_id = :cid"), {"cid": candidate_id})
        await db.execute(text("DELETE FROM candidates WHERE id = :cid"), {"cid": candidate_id})
        await db.commit()
    await dependencies.profile_cache().invalidate(candidate_id)
    for value in sorted(paths):
        try:
            resolved = Path(value).resolve()
            if candidate_dir in resolved.parents or resolved == candidate_dir:
                resolved.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("[account-delete] could not delete file %s: %s", value, exc)
    try:
        if candidate_dir.exists():
            shutil.rmtree(candidate_dir)
    except Exception as exc:
        logger.warning("[account-delete] could not remove storage dir %s: %s", candidate_dir, exc)
    return {"status": "deleted", "candidate_id": candidate_id}

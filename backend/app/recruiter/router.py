"""Backend-authorized recruiter sign-in and job management."""

import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import jwt
from app.db.infrastructure import SessionLocal
from app.job_ingestion.durable_indexing import enqueue_indexing_work, job_advisory_lock
from app.job_ingestion.job_ingestion_service import load_persisted_job_for_embedding
from app.job_ingestion.lifecycle import candidate_visible_where
from fastapi import APIRouter, Cookie, Form, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text

router = APIRouter(prefix="/recruiter", tags=["recruiter"])
AUTHORIZED_EMAIL = "info@pontis.one"
TOKEN_COOKIE = "eve_recruiter_session"
JOBS_PAGE_SIZE = 10
# Jobs created in this portal; only these can be edited or deleted here.
_OWN_JOB = """COALESCE(LOWER(jd.created_by_source) = 'recruiter_portal'
    AND jd.agency_id = CAST(:agency_id AS UUID), FALSE)"""
# Imported jobs are listed only while open, because their link stops working
# once they close. The portal's own jobs are listed whatever their status.
_LISTED_JOB = f"({_OWN_JOB} OR ({candidate_visible_where('jd')}))"
_JOB_CREATED_AT = "COALESCE(jd.created_at, 'epoch')"


def _secret() -> str:
    secret = os.environ.get("CANDIDATE_SESSION_SECRET") or os.environ.get(
        "JWT_SECRET_KEY"
    )
    if not secret or len(secret) < 32:
        raise HTTPException(500, "Recruiter authentication is not configured.")
    return secret


def _claims(token: str | None) -> dict:
    if not token or not _secret():
        raise HTTPException(401, "Recruiter authorization is required.")
    try:
        claims = jwt.decode(token, _secret(), algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise HTTPException(401, "Recruiter authorization is required.") from exc
    if claims.get("role") != "recruiter" or claims.get("email") != AUTHORIZED_EMAIL:
        raise HTTPException(403, "Recruiter authorization is required.")
    return claims


class JobIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    company_name: str = Field(min_length=1, max_length=300)
    description: str = Field(min_length=1)
    requirements: str = ""
    skills_required: list[str] = []
    experience_required: str | None = None
    location: str | None = None
    country: str | None = None
    employment_type: str | None = None
    remote_policy: str = "unknown"
    salary_range: str | None = None
    job_url: str | None = None
    # Existing database/API contract uses {"opportunity_type": "jobs"} for
    # ordinary jobs.
    opportunity_type: str = Field(default="jobs", pattern="^(jobs|intern)$")


def _frontend_url() -> str:
    value = os.environ.get("FRONTEND_URL", "http://localhost:3000").strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(500, "Frontend URL configuration is invalid.")
    return value


def _eve_job_url(job_id: str) -> str:
    return f"{_frontend_url()}/?job_id={job_id}"


def _pontis_agency_id() -> str:
    agency_id = os.environ.get("PONTIS_RECRUITER_AGENCY_ID", "").strip()
    if not agency_id:
        raise HTTPException(500, "Pontis recruiter agency is not configured.")
    try:
        return str(uuid.UUID(agency_id))
    except ValueError as exc:
        raise HTTPException(500, "Pontis recruiter agency is invalid.") from exc


@router.post("/sign-in")
async def sign_in(email: str = Form(...)):
    normalized = email.strip().casefold()
    if normalized != AUTHORIZED_EMAIL:
        raise HTTPException(
            403, "You are not authorized to access the recruiter portal."
        )
    token = jwt.encode(
        {
            "role": "recruiter",
            "email": AUTHORIZED_EMAIL,
            "exp": datetime.now(UTC) + timedelta(hours=8),
        },
        _secret(),
        algorithm="HS256",
    )
    from fastapi.responses import JSONResponse

    response = JSONResponse({"authorized": True})
    response.set_cookie(
        TOKEN_COOKIE,
        token,
        httponly=True,
        secure=os.environ.get("APP_ENV", "development").lower() == "production",
        samesite="lax",
        max_age=28800,
        path="/",
    )
    return response


@router.get("/session")
async def session(eve_recruiter_session: str | None = Cookie(default=None)):
    _claims(eve_recruiter_session)
    return {"authorized": True}


@router.post("/logout")
async def logout():
    from fastapi.responses import JSONResponse

    response = JSONResponse({"logged_out": True})
    response.delete_cookie(TOKEN_COOKIE, path="/")
    return response


def _encode_cursor(row: dict) -> str:
    return f"{int(row['is_own'])}|{row['sort_created_at'].isoformat()}|{row['id']}"


def _decode_cursor(cursor: str) -> dict:
    try:
        own, created_at, job_id = cursor.split("|")
        return {
            "cursor_own": {"0": 0, "1": 1}[own],
            "cursor_created_at": datetime.fromisoformat(created_at).isoformat(),
            "cursor_id": str(uuid.UUID(job_id)),
        }
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, "Invalid jobs page.") from exc


@router.get("/jobs")
async def jobs(
    cursor: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=JOBS_PAGE_SIZE, ge=1, le=100),
    eve_recruiter_session: str | None = Cookie(default=None),
):
    """One page of every job: the portal's own first, then imported, newest first.

    Paged by the last row shown rather than an offset, so jobs added by a sync
    while someone is browsing never repeat or skip a row.
    """
    _claims(eve_recruiter_session)
    after = _decode_cursor(cursor) if cursor else {}
    async with SessionLocal() as db:
        agency_id = _pontis_agency_id()
        base_url = _frontend_url()
        backfill = await db.execute(
            text("""
            UPDATE job_descriptions
            SET job_url = :base_url || '/?job_id=' || id::text, updated_at = NOW()
            WHERE LOWER(created_by_source) = 'recruiter_portal'
              AND agency_id = CAST(:agency_id AS UUID)
              AND NULLIF(BTRIM(job_url), '') IS NULL
        """),
            {"base_url": base_url, "agency_id": agency_id},
        )
        if backfill.rowcount:
            await db.commit()
        total = (
            await db.execute(
                text(f"SELECT COUNT(*) FROM job_descriptions jd WHERE {_LISTED_JOB}"),
                {"agency_id": agency_id},
            )
        ).scalar_one()
        # The inner CAST AS text lets the driver bind the timestamp as a string
        # whether the column is stored with or without a time zone.
        after_clause = (
            f"""
            AND (CAST({_OWN_JOB} AS int), {_JOB_CREATED_AT}, jd.id) < (
                CAST(:cursor_own AS int),
                CAST(CAST(:cursor_created_at AS text) AS timestamptz),
                CAST(:cursor_id AS UUID))
        """
            if after
            else ""
        )
        # The long text fields are only needed to edit the portal's own jobs.
        result = await db.execute(
            text(f"""
            SELECT jd.id, jd.title, jd.company_name, jd.opportunity_type,
                   jd.skills_required, jd.experience_required, jd.salary_range,
                   jd.location, jd.remote_policy, jd.employment_type,
                   CASE WHEN {_OWN_JOB} THEN jd.description END AS description,
                   CASE WHEN {_OWN_JOB} THEN jd.requirements END AS requirements,
                   jd.job_url, jd.created_at, jd.status, jd.job_status,
                   {_OWN_JOB} AS is_own, {_JOB_CREATED_AT} AS sort_created_at
            FROM job_descriptions jd
            WHERE {_LISTED_JOB} {after_clause}
            ORDER BY CAST({_OWN_JOB} AS int) DESC, {_JOB_CREATED_AT} DESC, jd.id DESC
            LIMIT :row_limit
        """),
            {"agency_id": agency_id, "row_limit": limit + 1, **after},
        )
        rows = result.mappings().all()
    page = [dict(row) for row in rows[:limit]]
    next_cursor = _encode_cursor(page[-1]) if len(rows) > limit else None
    for job in page:
        del job["sort_created_at"]
        # An imported job's job_url is the company's own apply page, so the
        # link to share is always built here instead of read from job_url.
        job["eve_url"] = _eve_job_url(str(job["id"]))
    return {"jobs": page, "total": total, "next_cursor": next_cursor}


@router.post("/jobs")
async def create_job(
    payload: JobIn,
    eve_recruiter_session: str | None = Cookie(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    _claims(eve_recruiter_session)
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(400, "Idempotency-Key header is required.")
    async with SessionLocal() as db:
        agency_id = _pontis_agency_id()
        agency = (
            await db.execute(
                text(
                    "SELECT id FROM agencies "
                    "WHERE id = CAST(:id AS UUID) AND is_active = TRUE"
                ),
                {"id": agency_id},
            )
        ).first()
        if not agency:
            raise HTTPException(500, "Pontis agency configuration is unavailable.")
        existing = (
            await db.execute(
                text("""
            SELECT rji.job_id, jd.job_url
            FROM recruiter_job_idempotency rji
            JOIN job_descriptions jd ON jd.id = rji.job_id
            WHERE rji.idempotency_key = :key
        """),
                {"key": idempotency_key.strip()},
            )
        ).first()
        if existing:
            return {
                "id": str(existing[0]),
                "job_url": existing[1],
                "indexing_status": "pending",
                "duplicate": True,
            }
        job_id = str(uuid.uuid4())
        job_url = _eve_job_url(job_id)
        skills = [skill.strip() for skill in payload.skills_required if skill.strip()]
        await db.execute(
            text(
                """
                INSERT INTO job_descriptions (
                    id, title, company_name, description, requirements,
                    skills_required, skills, experience_required, experience_level,
                    location, country, employment_type, remote_policy, salary_range,
                    job_url, structured_data, opportunity_type, is_active, status,
                    job_status, created_by_source, updated_by_source, source_app,
                    created_at, updated_at, agency_id)
                VALUES (
                    CAST(:id AS UUID), :title, :company_name, :description,
                    :requirements,
                    CAST(:skills AS json), CAST(:skills AS json), :experience_required,
                    COALESCE(:experience_required, 'unknown'),
                    :location, :country, :employment_type, :remote_policy,
                    :salary_range,
                    :job_url, CAST(:structured_data AS json), :opportunity_type, TRUE,
                    'active', 'active', 'recruiter_portal', 'recruiter_portal', 'ui',
                    NOW(), NOW(), :agency_id)
            """
            ),
            {
                **payload.model_dump(exclude={"skills_required", "job_url"}),
                "id": job_id,
                "job_url": job_url,
                "skills": json.dumps(skills),
                "structured_data": json.dumps(
                    {"source": "recruiter_portal", "skills": skills}
                ),
                "opportunity_type": payload.opportunity_type,
                "agency_id": agency[0],
            },
        )
        await db.execute(
            text(
                "INSERT INTO recruiter_job_idempotency (idempotency_key, job_id) "
                "VALUES (:key, CAST(:job_id AS UUID))"
            ),
            {"key": idempotency_key.strip(), "job_id": job_id},
        )
        await load_persisted_job_for_embedding(db, job_id)
        await enqueue_indexing_work(db, job_id, operation="upsert", lock_held=True)
        await db.commit()
    return {
        "id": job_id,
        "job_url": job_url,
        "indexing_status": "pending",
        "duplicate": False,
    }


@router.patch("/jobs/{job_id}")
async def update_job(
    job_id: str,
    payload: JobIn | None = None,
    eve_recruiter_session: str | None = Cookie(default=None),
):
    _claims(eve_recruiter_session)
    try:
        canonical_job_id = str(uuid.UUID(job_id))
    except ValueError as exc:
        raise HTTPException(400, "Invalid job ID.") from exc
    agency_id = _pontis_agency_id()
    async with SessionLocal() as db:
        if payload is None:
            result = await db.execute(
                text("""
                UPDATE job_descriptions
                SET job_url = :job_url, updated_at = NOW()
                WHERE id = CAST(:job_id AS UUID)
                  AND LOWER(created_by_source) = 'recruiter_portal'
                  AND agency_id = CAST(:agency_id AS UUID)
                RETURNING id, job_url
            """),
                {
                    "job_id": canonical_job_id,
                    "job_url": _eve_job_url(canonical_job_id),
                    "agency_id": agency_id,
                },
            )
            row = result.mappings().first()
            if not row:
                raise HTTPException(404, "Recruiter job was not found.")
            await db.commit()
            return {"id": str(row["id"]), "job_url": row["job_url"]}
        skills = [skill.strip() for skill in payload.skills_required if skill.strip()]
        result = await db.execute(
            text("""
            UPDATE job_descriptions
            SET title=:title, company_name=:company_name, description=:description,
                requirements=:requirements, skills_required=CAST(:skills AS json),
                skills=CAST(:skills AS json), experience_required=:experience_required,
                experience_level=COALESCE(:experience_required, 'unknown'),
                location=:location,
                country=:country, employment_type=:employment_type,
                remote_policy=:remote_policy,
                salary_range=:salary_range, opportunity_type=:opportunity_type,
                job_url=:job_url, updated_by_source='recruiter_portal', updated_at=NOW()
            WHERE id = CAST(:job_id AS UUID)
              AND LOWER(created_by_source) = 'recruiter_portal'
              AND agency_id = CAST(:agency_id AS UUID)
            RETURNING id, job_url
        """),
            {
                **payload.model_dump(exclude={"skills_required", "job_url"}),
                "job_id": canonical_job_id,
                "job_url": _eve_job_url(canonical_job_id),
                "skills": json.dumps(skills),
                "agency_id": _pontis_agency_id(),
            },
        )
        row = result.mappings().first()
        if not row:
            raise HTTPException(404, "Recruiter job was not found.")
        await load_persisted_job_for_embedding(db, canonical_job_id)
        await enqueue_indexing_work(
            db, canonical_job_id, operation="upsert", lock_held=True
        )
        await db.commit()
    return {
        "id": str(row["id"]),
        "job_url": row["job_url"],
        "indexing_status": "pending",
    }


@router.delete("/jobs/{job_id}")
async def delete_job(
    job_id: str, eve_recruiter_session: str | None = Cookie(default=None)
):
    _claims(eve_recruiter_session)
    try:
        canonical_job_id = str(uuid.UUID(job_id))
    except ValueError as exc:
        raise HTTPException(400, "Invalid job ID.") from exc
    agency_id = _pontis_agency_id()
    async with job_advisory_lock(canonical_job_id):
        async with SessionLocal() as db:
            await db.execute(
                text(
                    "DELETE FROM recruiter_job_idempotency "
                    "WHERE job_id = CAST(:job_id AS UUID)"
                ),
                {"job_id": canonical_job_id},
            )
            await db.execute(
                text(
                    "DELETE FROM job_indexing_work "
                    "WHERE target_job_id = CAST(:job_id AS UUID)"
                ),
                {"job_id": canonical_job_id},
            )
            result = await db.execute(
                text(
                    """
                    DELETE FROM job_descriptions
                    WHERE id = CAST(:job_id AS UUID)
                      AND LOWER(created_by_source) = 'recruiter_portal'
                      AND agency_id = CAST(:agency_id AS UUID)
                    RETURNING id
                """
                ),
                {"job_id": canonical_job_id, "agency_id": agency_id},
            )
            if not result.first():
                raise HTTPException(404, "Recruiter job was not found.")
            await db.commit()
    return {"id": canonical_job_id, "deleted": True, "indexing_status": "not_requested"}

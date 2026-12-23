"""Backend-authorized recruiter sign-in and job management."""
import os
import json
import uuid
from urllib.parse import urlparse
from datetime import UTC, datetime, timedelta

import jwt
from fastapi import APIRouter, Cookie, Form, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.db.infrastructure import SessionLocal
from app.job_ingestion.durable_indexing import enqueue_indexing_work
from app.job_ingestion.job_ingestion_service import load_persisted_job_for_embedding

router = APIRouter(prefix="/recruiter", tags=["recruiter"])
AUTHORIZED_EMAIL = "info@pontis.one"
TOKEN_COOKIE = "eve_recruiter_session"

def _secret() -> str:
    secret = os.environ.get("CANDIDATE_SESSION_SECRET") or os.environ.get("JWT_SECRET_KEY")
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


def _frontend_url() -> str:
    value = os.environ.get("FRONTEND_URL", "http://localhost:3000").strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(500, "Frontend URL configuration is invalid.")
    return value


def _eve_job_url(job_id: str) -> str:
    return f"{_frontend_url()}/?job_id={job_id}"

@router.post("/sign-in")
async def sign_in(email: str = Form(...)):
    normalized = email.strip().casefold()
    if normalized != AUTHORIZED_EMAIL:
        raise HTTPException(403, "You are not authorized to access the recruiter portal.")
    token = jwt.encode({"role": "recruiter", "email": AUTHORIZED_EMAIL, "exp": datetime.now(UTC) + timedelta(hours=8)}, _secret(), algorithm="HS256")
    from fastapi.responses import JSONResponse
    response = JSONResponse({"authorized": True})
    response.set_cookie(TOKEN_COOKIE, token, httponly=True, secure=os.environ.get("APP_ENV", "development").lower() == "production", samesite="lax", max_age=28800, path="/")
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

@router.get("/jobs")
async def jobs(eve_recruiter_session: str | None = Cookie(default=None)):
    _claims(eve_recruiter_session)
    async with SessionLocal() as db:
        base_url = _frontend_url()
        backfill = await db.execute(text("""
            UPDATE job_descriptions
            SET job_url = :base_url || '/?job_id=' || id::text, updated_at = NOW()
            WHERE LOWER(created_by_source) = 'recruiter_portal'
              AND NULLIF(BTRIM(job_url), '') IS NULL
        """), {"base_url": base_url})
        if backfill.rowcount:
            await db.commit()
        rows = (await db.execute(text("""SELECT id, title, location, job_url, created_at, status, job_status FROM job_descriptions WHERE LOWER(created_by_source) = 'recruiter_portal' ORDER BY created_at DESC"""))).mappings().all()
    return {"jobs": [dict(row) for row in rows]}

@router.post("/jobs")
async def create_job(payload: JobIn, eve_recruiter_session: str | None = Cookie(default=None), idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _claims(eve_recruiter_session)
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(400, "Idempotency-Key header is required.")
    async with SessionLocal() as db:
        agency_id = os.environ.get("PONTIS_RECRUITER_AGENCY_ID", "").strip()
        if not agency_id:
            raise HTTPException(500, "Pontis recruiter agency is not configured.")
        agency = (await db.execute(text("SELECT id FROM agencies WHERE id = CAST(:id AS UUID) AND is_active = TRUE"), {"id": agency_id})).first()
        if not agency:
            raise HTTPException(500, "Pontis agency configuration is unavailable.")
        existing = (await db.execute(text("""
            SELECT rji.job_id, jd.job_url
            FROM recruiter_job_idempotency rji
            JOIN job_descriptions jd ON jd.id = rji.job_id
            WHERE rji.idempotency_key = :key
        """), {"key": idempotency_key.strip()})).first()
        if existing:
            return {"id": str(existing[0]), "job_url": existing[1], "indexing_status": "pending", "duplicate": True}
        job_id = str(uuid.uuid4())
        job_url = _eve_job_url(job_id)
        skills = [skill.strip() for skill in payload.skills_required if skill.strip()]
        await db.execute(text("""INSERT INTO job_descriptions (id,title,company_name,description,requirements,skills_required,skills,experience_required,experience_level,location,country,employment_type,remote_policy,salary_range,job_url,structured_data,opportunity_type,is_active,status,job_status,created_by_source,updated_by_source,source_app,created_at,updated_at,agency_id) VALUES (CAST(:id AS UUID),:title,:company_name,:description,:requirements,CAST(:skills AS json),CAST(:skills AS json),:experience_required,COALESCE(:experience_required,'unknown'),:location,:country,:employment_type,:remote_policy,:salary_range,:job_url,CAST(:structured_data AS json),:opportunity_type,TRUE,'active','active','recruiter_portal','recruiter_portal','ui',NOW(),NOW(),:agency_id)"""), {**payload.model_dump(exclude={"skills_required", "job_url"}), "id": job_id, "job_url": job_url, "skills": json.dumps(skills), "structured_data": json.dumps({"source": "recruiter_portal", "skills": skills}), "opportunity_type": "jobs", "agency_id": agency[0]})
        await db.execute(text("INSERT INTO recruiter_job_idempotency (idempotency_key, job_id) VALUES (:key, CAST(:job_id AS UUID))"), {"key": idempotency_key.strip(), "job_id": job_id})
        await load_persisted_job_for_embedding(db, job_id)
        await enqueue_indexing_work(db, job_id, operation="upsert", lock_held=True)
        await db.commit()
    return {"id": job_id, "job_url": job_url, "indexing_status": "pending", "duplicate": False}


@router.patch("/jobs/{job_id}")
async def update_job_url(job_id: str, eve_recruiter_session: str | None = Cookie(default=None)):
    _claims(eve_recruiter_session)
    try:
        canonical_job_id = str(uuid.UUID(job_id))
    except ValueError as exc:
        raise HTTPException(400, "Invalid job ID.") from exc
    async with SessionLocal() as db:
        result = await db.execute(text("""
            UPDATE job_descriptions
            SET job_url = :job_url, updated_at = NOW()
            WHERE id = CAST(:job_id AS UUID)
              AND LOWER(created_by_source) = 'recruiter_portal'
            RETURNING id, job_url
        """), {"job_id": canonical_job_id, "job_url": _eve_job_url(canonical_job_id)})
        row = result.mappings().first()
        if not row:
            raise HTTPException(404, "Recruiter job was not found.")
        await db.commit()
    return {"id": str(row["id"]), "job_url": row["job_url"]}

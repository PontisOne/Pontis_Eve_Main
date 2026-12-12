"""Export a current-state recommendation snapshot without mutating services.

This module intentionally supports only ``reconstructed-current-state``.  It
does not replay a historical refresh and never calls matching, embeddings, or
persistence code.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

MODE = "reconstructed-current-state"
SECRET_ENV = "RECOMMENDATION_EXPORT_HMAC_SECRET"
EXPORT_ROOT_ENV = "RECOMMENDATION_EXPORT_ROOT"
HMAC_MIN_LENGTH = 32
EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
URL_RE = re.compile(r"https?://[^\s)]+", re.I)
PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d[\d().\- ]{7,}\d)(?!\w)")


class ExportSafetyError(RuntimeError):
    """Raised when export safety requirements are not satisfied."""


class ReadOnlyQdrantClient:
    """Narrow capability wrapper exposing only Qdrant scroll."""

    def __init__(self, client, collection_name: str):
        self._client = client
        self.collection_name = collection_name

    def scroll(self, **kwargs):
        return self._client.scroll(**kwargs)


def _pseudonym(value: str, namespace: bytes, secret: str) -> str:
    if not isinstance(secret, str) or len(secret) < HMAC_MIN_LENGTH:
        raise ExportSafetyError("export HMAC secret is missing or too short")
    if not isinstance(value, str) or not value.strip():
        raise ExportSafetyError("cannot pseudonymize an empty identifier")
    digest = hmac.new(
        secret.encode("utf-8"), namespace + value.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"hmac:v1:{digest}"


def pseudonymize_candidate(value: str, secret: str) -> str:
    return _pseudonym(value, b"eve-recommendation-candidate-v1\x00", secret)


def pseudonymize_job(value: str, secret: str) -> str:
    return _pseudonym(value, b"eve-recommendation-job-v1\x00", secret)


def redact_text(value: Any) -> str:
    """Remove contact data and URLs while retaining matching-relevant text."""
    text_value = str(value or "")
    text_value = URL_RE.sub("[redacted-url]", text_value)
    text_value = EMAIL_RE.sub("[redacted-email]", text_value)
    return PHONE_RE.sub("[redacted-phone]", text_value)


def _approved_output_dir(value: str) -> Path:
    root_value = os.environ.get(EXPORT_ROOT_ENV)
    if not root_value:
        raise ExportSafetyError(f"{EXPORT_ROOT_ENV} must be configured")
    root = Path(root_value).resolve()
    output = Path(value).resolve()
    if output == root or root not in output.parents:
        raise ExportSafetyError("output directory is outside the approved export root")
    if output.exists() and any(output.iterdir()):
        raise ExportSafetyError("output directory must be absent or empty")
    return output


def validate_arguments(mode: str, confirmation: bool, output_dir: str) -> Path:
    if mode != MODE:
        raise ExportSafetyError(
            f"unsupported mode {mode!r}; only {MODE!r} is supported"
        )
    if not confirmation:
        raise ExportSafetyError("--confirm-read-only-production-export is required")
    return _approved_output_dir(output_dir)


async def _read_rows(session_factory, query: str, params: dict[str, Any] | None = None):
    """Run one fixed query in a read-only transaction; never commit."""
    async with session_factory() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        result = await db.execute(text(query), params or {})
        return [dict(row) for row in result.mappings().all()]


def _candidate_snapshot(
    row: dict[str, Any], preferences: dict[str, Any], secret: str, source_at: str
) -> dict[str, Any]:
    candidate_id = str(row["id"])
    return {
        "candidate_key": pseudonymize_candidate(candidate_id, secret),
        "matching_profile_revision": row.get("matching_profile_revision"),
        "last_full_recommendation_revision": row.get(
            "last_full_recommendation_revision"
        ),
        "experience": {
            "reported_experience_years": row.get("experience_years"),
            "total_experience_years": row.get("total_experience_years"),
        },
        "work_experience": _approved_work_experience(row.get("work_experience")),
        "skills": _string_list(row.get("skills")),
        "target_roles": _string_list(
            preferences.get("preferred_roles") or row.get("preferred_roles")
        ),
        "preferences": {
            key: preferences.get(key)
            for key in (
                "preferred_locations",
                "employment_types",
                "remote_preference",
                "willing_to_relocate",
                "opportunity_type",
            )
            if preferences.get(key) is not None
        },
        "provenance": {
            "snapshot_at": source_at,
            "source": "reconstructed_current_state",
            "raw_candidate_id_exported": False,
        },
    }


def _string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            value = [value]
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _approved_work_experience(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    if not isinstance(value, list):
        return []
    return [
        {
            "start_date": item.get("start_date") or item.get("startDate"),
            "end_date": item.get("end_date") or item.get("endDate"),
            "is_current": bool(item.get("is_current") or item.get("current")),
        }
        for item in value
        if isinstance(item, dict) and (item.get("start_date") or item.get("startDate"))
    ]


def _classify_job(
    row: dict[str, Any], qdrant_ids: set[str], secret: str
) -> dict[str, Any]:
    raw_id = str(row["id"])
    candidate_visible = bool(row.get("candidate_visible"))
    expected_type = str(row.get("candidate_opportunity_type") or "jobs")
    actual_type = str(row.get("opportunity_type") or "jobs")
    if not bool(row.get("postgres_exists", True)):
        lifecycle = "absent_from_postgres"
    elif actual_type != expected_type:
        lifecycle = "opportunity_type_excluded"
    elif candidate_visible:
        lifecycle = "visible"
    else:
        lifecycle = "lifecycle_ineligible"
    return {
        "job_key": pseudonymize_job(raw_id, secret),
        "current_index_present": raw_id in qdrant_ids,
        "job_content": {
            "title": redact_text(row.get("title")),
            "description": redact_text(row.get("description")),
            "requirements": redact_text(row.get("requirements")),
            "skills": _string_list(row.get("skills")),
            "skills_required": row.get("skills_required") or [],
            "responsibilities": redact_text(row.get("responsibilities")),
            "experience_required": redact_text(row.get("experience_required")),
            "experience_level": redact_text(row.get("experience_level")),
        },
        "database": {
            "postgres_exists": True,
            "candidate_visible": candidate_visible,
            "lifecycle_classification": lifecycle,
            "opportunity_type": actual_type,
        },
    }


def _qdrant_payload_ids(client) -> tuple[set[str], bool]:
    ids: set[str] = set()
    offset = None
    try:
        while True:
            points, offset = client.scroll(
                collection_name=client.collection_name,
                limit=256,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for point in points:
                payload = getattr(point, "payload", None)
                job_id = payload.get("job_id") if isinstance(payload, dict) else None
                if isinstance(job_id, str) and job_id.strip():
                    ids.add(job_id.strip())
            if offset is None:
                break
    except Exception:
        return ids, False
    return ids, True


async def collect_snapshot(
    session_factory, qdrant_client, candidate_id: str, correlation_id: str, secret: str
) -> dict[str, Any]:
    source_at = datetime.now(UTC).isoformat()
    candidate_rows = await _read_rows(
        session_factory,
        """SELECT id, matching_profile_revision, last_full_recommendation_revision,
                  experience_years, total_experience_years, work_experience,
                  skills, preferred_roles
           FROM candidates WHERE id = :candidate_id""",
        {"candidate_id": candidate_id},
    )
    if len(candidate_rows) != 1:
        raise ExportSafetyError("candidate snapshot was not uniquely found")
    preference_rows = await _read_rows(
        session_factory,
        """SELECT preferred_roles, preferred_locations, employment_types,
                  remote_preference, willing_to_relocate, opportunity_type
           FROM candidate_preferences WHERE candidate_id = :candidate_id""",
        {"candidate_id": candidate_id},
    )
    preferences = preference_rows[0] if preference_rows else {}
    qdrant_ids, qdrant_complete = _qdrant_payload_ids(qdrant_client)
    job_rows = await _read_rows(
        session_factory,
        """SELECT id, title, description, requirements, skills, skills_required,
                  experience_required, experience_level, responsibilities,
                  is_active, status, job_status, opportunity_type,
                  (is_active IS TRUE
                   AND LOWER(COALESCE(status, '')) IN ('active','open','published')
                   AND LOWER(COALESCE(job_status, '')) IN ('active','open','published')
                   AND NULLIF(BTRIM(job_url), '') IS NOT NULL
                   AND BTRIM(job_url) ~* '^https?://[^[:space:]]+$')
                   AS candidate_visible,
                  TRUE AS postgres_exists,
                  :candidate_opportunity_type AS candidate_opportunity_type
           FROM job_descriptions""",
        {"candidate_opportunity_type": preferences.get("opportunity_type") or "jobs"},
    )
    jobs = [_classify_job(row, qdrant_ids, secret) for row in job_rows]
    known_ids = {str(row["id"]) for row in job_rows}
    for missing_id in sorted(qdrant_ids - known_ids):
        jobs.append(
            {
                "job_key": pseudonymize_job(missing_id, secret),
                "current_index_present": True,
                "job_content": None,
                "database": {
                    "postgres_exists": False,
                    "candidate_visible": False,
                    "lifecycle_classification": "absent_from_postgres",
                    "opportunity_type": None,
                },
            }
        )
    telemetry = {
        "schema_version": 1,
        "event": "recommendation_snapshot_reconstruction",
        "refresh_correlation_id": correlation_id,
        "snapshot_at": source_at,
        "mode": MODE,
        "historical_refresh_telemetry_available": False,
        "current_state": {
            "qdrant_payload_job_ids": len(qdrant_ids),
            "postgres_job_rows": len(job_rows),
            "postgres_visible_jobs": sum(
                bool(row.get("candidate_visible")) for row in job_rows
            ),
        },
        "limitation": "Current inventory is not the historical retrieval result set.",
    }
    return {
        "candidate": _candidate_snapshot(
            candidate_rows[0], preferences, secret, source_at
        ),
        "jobs": jobs,
        "telemetry": telemetry,
        "complete": bool(qdrant_complete),
    }


def _write_export(output: Path, snapshot: dict[str, Any]) -> None:
    output.mkdir(parents=True, exist_ok=True)
    files = {
        "candidate_snapshot.json": snapshot["candidate"],
        "refresh_telemetry.json": snapshot["telemetry"],
    }
    for name, payload in files.items():
        (output / name).write_text(
            json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8"
        )
    with (output / "retrieved_jobs.jsonl").open(
        "w", encoding="utf-8", newline="\n"
    ) as handle:
        for job in snapshot["jobs"]:
            handle.write(json.dumps(job, default=str) + "\n")
    manifest = {
        "schema_version": 1,
        "export_type": "recommendation_read_only",
        "mode": MODE,
        "source_snapshot_at": snapshot["telemetry"]["snapshot_at"],
        "refresh_correlation_id": snapshot["telemetry"]["refresh_correlation_id"],
        "complete": snapshot["complete"],
        "safety": {
            "postgres_transaction_read_only": True,
            "writes_performed": False,
            "qdrant_mutations_called": False,
            "recommendation_refresh_triggered": False,
            "embeddings_generated": False,
            "secrets_printed": False,
        },
    }
    (output / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    hashes = {}
    for path in sorted(output.iterdir()):
        if path.name != "integrity.json":
            hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    (output / "integrity.json").write_text(
        json.dumps({"sha256": hashes}, indent=2) + "\n", encoding="utf-8"
    )


async def run(args: argparse.Namespace) -> None:
    output = validate_arguments(
        args.mode, args.confirm_read_only_production_export, args.output_dir
    )
    secret = os.environ.get(SECRET_ENV)
    if not secret:
        raise ExportSafetyError(f"{SECRET_ENV} is required")
    from app.db.infrastructure import SessionLocal
    from app.job_ingestion.qdrant_service import create_qdrant_client, get_qdrant_config

    config = get_qdrant_config()
    client = ReadOnlyQdrantClient(create_qdrant_client(config), config.collection_name)
    snapshot = await collect_snapshot(
        SessionLocal, client, args.candidate_id, args.refresh_correlation_id, secret
    )
    _write_export(output, snapshot)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-id", required=True)
    parser.add_argument("--refresh-correlation-id", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--confirm-read-only-production-export", action="store_true")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except ExportSafetyError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

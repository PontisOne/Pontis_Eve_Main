"""Construction-only checks for the PR4 Resume/Documents runtime contract."""

from __future__ import annotations

import inspect
import asyncio
import os
from functools import partial
from pathlib import Path


os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://user:password@127.0.0.1:5432/testdb",
)
os.environ.setdefault("GROQ_API_KEY", "construction-test-key")
_test_docs_dir = Path(__file__).resolve().parents[1] / ".resume-dependency-test-docs"
os.environ.setdefault("EVE_DOCS_DIR", str(_test_docs_dir))

import server  # noqa: E402
from app.api.resume_routes import ResumeRouteDependencies  # noqa: E402
from app.services import (  # noqa: E402
    application_service,
    candidate_onboarding_service,
    candidate_persistence_service,
    resume_management_service,
    resume_text_service,
)
from app.services import candidate_document_service, document_storage  # noqa: E402


def _assert_callable(value) -> None:
    assert callable(value)


def test_complete_resume_route_dependency_factory_is_constructible():
    dependencies = server._build_resume_route_dependencies()

    assert isinstance(dependencies, ResumeRouteDependencies)
    for field in (
        "get_candidate_row",
        "get_job_match_improvement_row",
        "authorize_candidate",
        "verify_candidate_session",
        "get_bearer_token",
        "verify_document_view_session",
        "read_upload_limited",
        "document_media_type",
        "trigger_matching",
        "application_resume_path",
    ):
        _assert_callable(getattr(dependencies, field))
    assert dependencies.application_service is application_service
    assert dependencies.application_dependencies is not None
    assert dependencies.max_resume_bytes == server.MAX_RESUME_BYTES


def test_nested_resume_management_and_text_dependencies_are_real_contracts():
    dependencies = server._build_resume_route_dependencies()
    management = dependencies.resume_management

    assert isinstance(management, resume_management_service.ResumeManagementDependencies)
    for field in (
        "session_local",
        "parse_raw_data",
        "resolve_document_path",
        "candidate_storage_dir",
        "document_media_type",
        "read_pdf_text",
        "parse_resume",
        "upsert_candidate",
        "load_candidate_certificates",
        "normalize_frontend",
        "get_candidate_row",
        "profile_cache",
        "is_candidate_resume_path",
        "backfill_skill_evidence",
        "normalize_skills",
        "pdf_filename",
        "pdf_safe_text",
    ):
        _assert_callable(getattr(management, field))

    text_dependencies = server._build_resume_route_dependencies().resume_management
    assert callable(text_dependencies.read_pdf_text)
    assert callable(text_dependencies.parse_resume)


def test_application_resume_dependency_is_connected_to_real_service_contract():
    dependencies = server._build_resume_route_dependencies()
    application_dependencies = dependencies.application_dependencies

    assert isinstance(
        application_dependencies, application_service.ApplicationDependencies
    )
    for field in (
        "session_local",
        "application_filename",
        "application_storage_key",
        "application_path",
        "candidate_storage_dir",
        "candidate_resume_path",
        "parse_raw_data",
        "http_exception",
    ):
        _assert_callable(getattr(application_dependencies, field))

    assert inspect.iscoroutinefunction(application_service.persist_application_resume)
    assert application_service.persist_application_resume.__module__ == (
        "app.services.application_service"
    )


def test_candidate_persistence_contract_is_connected_without_database_execution():
    dependencies = server._build_resume_route_dependencies()
    persistence = dependencies.resume_management.upsert_candidate

    assert inspect.iscoroutinefunction(persistence)
    assert persistence.__module__ == "server"

    direct = candidate_persistence_service.CandidatePersistenceDependencies(
        session_local=lambda: server.SessionLocal(),
        documents_dir=lambda: server.DOCS_DIR,
        profile_cache=lambda: server.profile_cache,
        normalize_certifications=server._normalize_certifications,
        normalize_skills=server._normalize_skills,
        normalize_resume_opportunity_type=server._resume_candidate_opportunity_type,
        candidate_certification_sources=server._candidate_certification_sources,
        merge_projects=server._merge_projects,
        projects_explicitly_named_in_work_experience=(
            server._projects_explicitly_named_in_work_experience
        ),
        normalize_profile_text=server._normalize_profile_text,
        append_demonstrated_skill_evidence=server._append_demonstrated_skill_evidence,
        merge_resume_into_existing_profile=server._merge_resume_into_existing_profile,
        is_actual_job_role=server._is_actual_job_role,
        resolve_google_identity=server._create_google_identity_or_resolve_winner,
        logger=server.logger,
        http_exception_type=server.HTTPException,
    )
    assert isinstance(
        direct, candidate_persistence_service.CandidatePersistenceDependencies
    )
    required_fields = set(direct.__dataclass_fields__) - {"associate_telemetry"}
    assert all(getattr(direct, field) is not None for field in required_fields)


def test_onboarding_contract_fields_are_constructible_without_invoking_io():
    employment_gap_dependencies = (
        candidate_persistence_service.EmploymentGapSeedDependencies(
            session_local=lambda: server.SessionLocal(),
            detect_employment_gap=server._detect_employment_gap,
            parse_raw_data=server._parse_raw_data,
            normalize_profile_key=server._normalize_profile_key,
            profile_cache=lambda: server.profile_cache,
            logger=server.logger,
        )
    )
    onboarding = candidate_onboarding_service.CandidateOnboardingDependencies(
        verify_candidate_session=server._verify_candidate_session_token,
        get_bearer_token=server._get_bearer_token,
        verify_google_registration=server._verify_google_registration_token,
        read_upload_limited=server._read_upload_limited,
        extract_resume_text=server._extract_resume_text,
        parse_resume=server._parse_resume_with_llm,
        session_local=lambda: server.SessionLocal(),
        upsert_candidate=server._resume_route_dependencies.resume_management.upsert_candidate,
        trigger_matching=server._trigger_matching,
        seed_employment_gaps=partial(
            candidate_persistence_service.seed_employment_gaps_after_parse,
            dependencies=employment_gap_dependencies,
        ),
        normalize_frontend=server._normalize_for_frontend,
        issue_session_token=server._issue_candidate_session_token,
        http_exception=server.HTTPException,
        max_resume_bytes=server.MAX_RESUME_BYTES,
    )

    assert isinstance(onboarding, candidate_onboarding_service.CandidateOnboardingDependencies)
    assert all(getattr(onboarding, field) is not None for field in onboarding.__dataclass_fields__)


def test_production_onboarding_uses_extracted_text_services(monkeypatch):
    extracted = ("extracted text", False)
    monkeypatch.setattr(
        server._resume_text_service,
        "extract_resume_text",
        lambda data, extension, dependencies: extracted,
    )
    async def extracted_parse(*args, **kwargs):
        return {"name": "Candidate"}

    monkeypatch.setattr(server._resume_text_service, "parse_resume_with_llm", extracted_parse)
    onboarding = server._candidate_route_dependencies.onboarding

    assert onboarding.extract_resume_text(b"resume", ".pdf") == extracted
    assert asyncio.run(onboarding.parse_resume("resume text")) == {"name": "Candidate"}


def test_production_onboarding_uses_extracted_persistence(monkeypatch):
    calls = []

    async def extracted_upsert(*args, **kwargs):
        calls.append((args, kwargs))
        return "candidate-1"

    monkeypatch.setattr(
        server._candidate_persistence_service,
        "upsert_candidate",
        extracted_upsert,
    )
    result = asyncio.run(
        server._candidate_route_dependencies.onboarding.upsert_candidate(
            {"name": "Candidate"}, "fingerprint", b"resume", "resume.pdf"
        )
    )

    assert result == "candidate-1"
    assert calls and calls[0][1]["dependencies"].__class__ is candidate_persistence_service.CandidatePersistenceDependencies


def test_production_storage_uses_extracted_path_and_media_type_services():
    dependencies = server._build_resume_route_dependencies()
    safe = dependencies.resume_management.resolve_document_path(
        "candidate-1", "resume", "../../outside.pdf"
    )

    assert safe == (Path(server.DOCS_DIR) / "candidate-1" / "resume" / "outside.pdf").resolve()
    assert dependencies.resume_management.document_media_type(Path("resume.pdf")) == "application/pdf"
    assert document_storage.document_media_type(Path("certificate.png")) == "image/png"
    assert candidate_document_service.resolve_application_resume_storage_key(
        "candidate-1",
        "application_resumes/../outside.pdf",
        dependencies.application_dependencies,
    ) is None

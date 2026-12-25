import asyncio
import json
import sys
import types
from datetime import UTC, datetime

import httpx
import pytest

from app.job_ingestion.connectors.fantastic import (
    FantasticAPIError,
    FantasticClient,
    FantasticConfig,
    _is_indian_job,
    approved_job_title_category,
    is_approved_job_title,
    APPROVED_ROLE_CATEGORIES,
    APPROVED_ROLE_COVERAGE,
    IT_TITLE_SEARCH,
)
from app.job_ingestion.job_ingestion_service import _metadata_params, upsert_ats_job
from app.job_ingestion.job_skill_extraction import extract_missing_job_skills
from app.job_ingestion.normalize import normalize_fantastic
from app.job_ingestion.scheduler import _log_fantastic_upsert_error


def _record(**overrides):
    record = {
        "id": "fj-1",
        "organization": "Acme",
        "title": "Backend Engineer",
        "description_text": "Build APIs",
        "url": "https://jobs.example/fj-1",
        "locations_derived": ["Bengaluru", "India"],
        "date_posted": "2020-07-16T22:10:27+05:30",
        "date_created": "2026-07-16T22:10:27+05:30",
        "ai_employment_type": "Full-time",
        "ai_experience_level": "Senior",
        "ai_requirements_summary": "5 years",
        "ai_work_arrangement": "Hybrid",
        "ai_key_skills": ["Python", "FastAPI"],
        "salary_range": "₹20L-₹30L",
        "source": "greenhouse",
        "source_type": "ats",
    }
    record.update(overrides)
    return record


def test_normalization_preserves_fields_and_binds_datetime():
    job = normalize_fantastic(_record())
    assert job["ats_type"] == "fantastic" and job["location"] == "Bengaluru, India"
    assert job["skills"] == ["Python", "FastAPI"]
    assert job["skills_required"] == []
    assert job["employment_type"] == "Full-time"
    assert isinstance(job["created_at"], datetime)
    assert isinstance(
        _metadata_params(job)["created_at"], datetime
    )  # asyncpg regression guard
    assert job["created_at"].year == 2020
    assert job["structured_data"]["source"] == "greenhouse"


def test_fantastic_valid_native_skills_skip_llm_and_preserve_both_arrays(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "groq_client",
        types.SimpleNamespace(
            GroqClientPool=lambda: (_ for _ in ()).throw(
                AssertionError("LLM should not be called")
            )
        ),
    )
    job = normalize_fantastic(
        _record(ai_key_skills=["Python", "FastAPI"], ai_keywords=["SQL"])
    )
    job["structured_data"].update(
        {
            "metadata_extraction_status": "complete",
            "skill_extraction": {"must_have_skills": ["Python"]},
        }
    )

    result = asyncio.run(extract_missing_job_skills(job))

    assert result is job
    assert result["skills"] == ["Python", "FastAPI", "SQL"]
    assert result["skills_required"] == []


@pytest.mark.parametrize("required_skills", [None, []])
def test_fantastic_missing_or_empty_required_skills_triggers_skill_split_extraction(
    monkeypatch, required_skills
):
    calls = []

    class Completions:
        async def create(self, **kwargs):
            calls.append(kwargs)
            message = types.SimpleNamespace(
                content=json.dumps({"skills": ["Postgres"]})
            )
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(message=message)]
            )

    class Client:
        def __init__(self):
            self.chat = types.SimpleNamespace(completions=Completions())

    monkeypatch.setitem(
        sys.modules, "sarvam_client", types.SimpleNamespace(SarvamClient=Client)
    )
    job = normalize_fantastic(_record())
    job["skills_required"] = required_skills

    result = asyncio.run(extract_missing_job_skills(job))

    assert len(calls) == 1
    assert result["skills"] == ["Python", "FastAPI", "PostgreSQL"]


def test_normalization_falls_back_locations_and_rejects_bad_url():
    job = normalize_fantastic(
        _record(
            locations_derived=None,
            locations_alt="Remote",
            url="javascript:bad",
            ai_key_skills="Python, SQL",
            date_posted=None,
        )
    )
    assert job["location"] == "Remote" and job["job_url"] is None
    assert job["skills"] == ["Python", "SQL"] and job["skills_required"] == []
    assert job["created_at"] is None


def test_normalization_uses_source_date_posted_not_fantastic_record_created_at():
    job = normalize_fantastic(
        _record(date_posted="2020-01-02T03:04:05Z", date_created="2026-01-02T03:04:05Z")
    )
    assert job["created_at"] == datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_client_makes_one_request_per_country_and_ignores_page_overrides():
    calls = []

    def handler(request):
        calls.append(request)
        offset = int(request.url.params["offset"])
        return httpx.Response(
            200, json={"jobs": [_record(id=str(len(calls)))]}
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await FantasticClient(
                FantasticConfig(
                    "key",
                    limit=2,
                    max_pages=3,
                    max_jobs_per_run=3,
                    max_requests_per_run=2,
                ),
                client,
            ).fetch_active_ats()

    assert len(asyncio.run(run())) == 1 and len(calls) == 1
    assert [int(call.url.params["offset"]) for call in calls] == [0]
    assert [call.url.params["limit"] for call in calls] == ["250"]
    assert [call.url.params["location"] for call in calls] == [
        "India OR United States OR Canada OR Australia"
    ]
    assert all(call.url.params["ai_experience_level"] == "0-2,2-5,5-10" for call in calls)
    assert all(call.url.params["title_advanced"] == IT_TITLE_SEARCH for call in calls)
    assert all("Bengaluru" not in call.url.params["location"] for call in calls)


def test_environment_cannot_change_request_or_page_budget(monkeypatch):
    monkeypatch.setenv("FANTASTIC_MAX_REQUESTS_PER_RUN", "1")
    monkeypatch.setenv("FANTASTIC_MAX_PAGES", "99")
    monkeypatch.setenv("FANTASTIC_LIMIT", "1")

    config = FantasticConfig.from_env()

    assert config.max_requests_per_run == 2
    assert config.max_pages == 1
    assert config.limit == 250


def test_environment_cannot_change_shared_job_budget(monkeypatch):
    monkeypatch.setenv("FANTASTIC_MAX_JOBS_PER_RUN", "1")

    assert FantasticConfig.from_env().max_jobs_per_run == 1000


def test_active_job_boards_uses_one_request_per_country_and_filters():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"jobs": [_record(id=f"jb-{len(calls)}")]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await FantasticClient(
                FantasticConfig(
                    "key",
                    limit=1,
                    max_pages=2,
                    max_jobs_per_run=2,
                    max_requests_per_run=2,
                ),
                client,
            ).fetch_active_job_boards()

    assert len(asyncio.run(run())) == 1
    assert all(call.url.path.endswith("/v1/active-jb") for call in calls)
    assert [call.url.params["location"] for call in calls] == [
        "India OR United States OR Canada OR Australia"
    ]
    assert all(call.url.params["limit"] == "250" for call in calls)
    assert all(call.url.params["offset"] == "0" for call in calls)
    assert all(call.url.params["ai_experience_level"] == "0-2,2-5,5-10" for call in calls)
    assert all(call.url.params["title_advanced"] == IT_TITLE_SEARCH for call in calls)


def test_fantastic_title_query_contains_all_role_families():
    assert "'machine learning engineer'" in IT_TITLE_SEARCH
    assert "'talent acquisition specialist'" in IT_TITLE_SEARCH
    assert "'healthcare professional'" in IT_TITLE_SEARCH
    assert "'civil engineer'" in IT_TITLE_SEARCH


@pytest.mark.parametrize("title", [
    "Senior Machine Learning Engineer", "BI Developer", "React and Python Full Stack Developer",
    "SAP Functional Consultant", "Talent Acquisition Partner", "Registered Nurse",
    "Civil Site Engineer", "Heavy Diesel Mechanic", "Restaurant Manager",
    "Junior MLOps Engineer", "ECE Educational Assistant", "CHRO",
])
def test_approved_title_variations_are_accepted(title):
    assert is_approved_job_title(title)
    assert approved_job_title_category(title)


@pytest.mark.parametrize("title", [
    "General Accountant", "Graphic Designer", "Marketing Intern", "Random Recruiter",
    "Salesforce Administrator", "Chef", "Project Coordinator",
])
def test_unrelated_titles_are_rejected(title):
    assert not is_approved_job_title(title)


def test_description_terms_do_not_make_title_eligible():
    assert not is_approved_job_title("Operations Coordinator")


@pytest.mark.parametrize("title", [
    "Senior AI Engineer", "Junior Data Scientist", "Lead BI Specialist", "Staff Full-Stack Software Developer",
    "Principal Cloud Architect", "Senior MLOps Engineer", "Cybersecurity Analyst", "ERP Consultant",
    "RPA Developer", "Service Desk Technician", "QA Automation Test Engineer", "Data Center Commissioning Manager",
    "Prompt Engineer", "AI Strategist", "Semiconductor Design Engineer", "Product Manager",
    "Financial Risk Manager", "Sales Executive", "Performance Marketing Specialist", "Commercial Real Estate Specialist",
    "Talent Acquisition Partner", "HR Operations Specialist", "HR Generalist", "HR Executive", "CHRO",
    "Customer Support Specialist", "Supply Chain Operations Manager", "Delivery Operations Executive", "Retail Supervisor",
    "Clinical Research Associate", "Medical Coder", "Healthcare Professional", "Nursing Professional",
    "Disability Support Worker", "Pharmacy Technician", "Nurse Practitioner", "Behavioral Therapist",
    "EdTech Academic Counselor", "Secondary School Teacher", "ECE Educational Assistant", "Renewable Energy Technician",
    "Mining Technician", "Civil Site Engineer", "Electrician", "Construction Millwright", "Long-Haul Truck Driver",
])
def test_every_approved_role_category_has_a_positive_title(title):
    assert is_approved_job_title(title)


def test_approved_role_catalog_has_all_45_categories():
    assert len(APPROVED_ROLE_CATEGORIES) == 45
    assert len(set(APPROVED_ROLE_CATEGORIES)) == 45
    assert tuple(APPROVED_ROLE_COVERAGE) == APPROVED_ROLE_CATEGORIES


@pytest.mark.parametrize("category", APPROVED_ROLE_CATEGORIES)
def test_each_approved_category_has_api_backend_and_positive_coverage(category):
    api_term, positive_title = APPROVED_ROLE_COVERAGE[category]
    assert api_term in IT_TITLE_SEARCH
    assert is_approved_job_title(positive_title)
    assert approved_job_title_category(positive_title)


@pytest.mark.parametrize("title", [
    "QA Manager", "SAP Analyst", "Automation Specialist", "Teacher Assistant",
    "Real Estate Accountant", "Marketing Intern", "Salesforce Administrator",
    "Restaurant Chef", "Generic Operations Manager", "Healthcare Software Sales",
])
def test_borderline_unrelated_titles_are_rejected(title):
    assert not is_approved_job_title(title)


def test_fantastic_location_filter_is_conservative():
    assert _is_indian_job(_record())
    assert _is_indian_job(_record(locations_normalized=["Bengaluru, Karnataka, India"]))
    assert _is_indian_job(_record(locations_normalized_structured=[{"country_code": "IN", "country": "India"}]))
    assert not _is_indian_job(_record(locations_derived=["New York", "United States"]))
    assert not _is_indian_job(_record(locations_derived=["London", "United Kingdom"]))
    assert not _is_indian_job(_record(locations_derived=["Toronto", "Canada"]))
    assert not _is_indian_job(_record(locations_derived=["Berlin", "Germany"]))
    assert _is_indian_job(_record(countries_derived=["IN"], locations_derived=["Bengaluru"]))
    assert not _is_indian_job(_record(locations_derived=["Remote"]))
    assert not _is_indian_job(_record(locations_normalized=["Bengaluru, Karnataka, United States"]))
    assert not _is_indian_job(_record(locations_derived=None, countries_derived=None))


def test_client_relies_on_api_title_filter_without_mutating_records():
    accepted = _record(id="accepted", title="Python Developer")
    calls = []

    def handler(request):
        calls.append(request)
        assert "sales" in request.url.params["title_advanced"]
        return httpx.Response(200, json={"jobs": [accepted]})

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            return await FantasticClient(FantasticConfig("key"), client).fetch_active_ats()

    result = asyncio.run(run())
    assert result == [accepted]
    assert len(calls) == 1


def test_fantastic_country_is_normalized_from_structured_country():
    indian = normalize_fantastic(
        _record(
            countries_derived=["IND"],
            locations_derived=["Bengaluru", "Karnataka", "India"],
        )
    )
    foreign = normalize_fantastic(
        _record(
            countries_derived=["United States"],
            locations_derived=["New York", "United States"],
        )
    )
    unknown = normalize_fantastic(
        _record(countries_derived=None, locations_derived=["Remote"])
    )
    assert indian["country_code"] == "IN" and indian["country"] == "India"
    assert foreign["country_code"] == "US" and foreign["country"] == "United States"
    assert unknown["country_code"] == ""


@pytest.mark.parametrize("status", [401, 429, 500])
def test_client_stops_on_provider_errors(status):
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(status))
        ) as client:
            await FantasticClient(FantasticConfig("key"), client).fetch_active_ats()

    with pytest.raises(FantasticAPIError):
        asyncio.run(run())


def test_global_insert_bypasses_company_scoped_ats_validation(monkeypatch):
    class Result:
        def __init__(self, row=None):
            self.row = row

        def first(self):
            return self.row

        def scalar_one(self):
            return "new-id"

    class Session:
        def __init__(self):
            self.insert = None

        async def execute(self, statement, params=None):
            sql = str(statement)
            assert "FROM company_registry" not in sql
            if "INSERT" in sql:
                self.insert = params
                self.insert.setdefault("company_registry_id", None)
                self.insert.setdefault("agency_id", None)
                self.insert.setdefault("ats_type", "fantastic")
                self.insert.setdefault("ats_job_id", "fj-1")
                return Result()
            if "FROM job_descriptions" in sql:
                persisted = dict(self.insert or {})
                persisted["id"] = "new-id"
                persisted.update({"status": "active", "job_status": "active", "is_active": True})
                return Result(persisted)
            return Result()

        async def commit(self):
            pass

    async def company_scoped_agency(*_):
        raise AssertionError(
            "Fantastic must not use company-scoped ATS agency validation"
        )

    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.get_or_create_ats_agency",
        company_scoped_agency,
    )
    session = Session()
    job = normalize_fantastic(_record())
    job["job_url"] = None
    assert asyncio.run(upsert_ats_job(session, job)) == "new-id"
    assert session.insert["company_registry_id"] is None
    assert session.insert["agency_id"] is None
    assert session.insert["ats_type"] == "fantastic"
    assert session.insert["ats_job_id"] == "fj-1"


def test_fantastic_upsert_error_log_preserves_postgres_diagnostics(caplog):
    """Regression guard for Railway logs: do not collapse asyncpg diagnostics."""

    class UniqueViolationError(Exception):
        sqlstate = "23505"
        constraint_name = "uq_job_descriptions_ats_type_ats_job_id"
        column_name = None

        def __str__(self):
            return "duplicate key value violates unique constraint"

    with caplog.at_level("WARNING"):
        _log_fantastic_upsert_error(
            UniqueViolationError(),
            {
                "ats_job_id": "fj-1",
                "title": "Backend Engineer",
                "structured_data": {"secret": "never logged"},
            },
        )

    message = caplog.messages[-1]
    assert "exception_class=UniqueViolationError" in message
    assert "exception_message=duplicate key value violates unique constraint" in message
    assert "sqlstate=23505" in message
    assert "constraint=uq_job_descriptions_ats_type_ats_job_id" in message
    assert "column=None" in message
    assert "id=fj-1" in message and "title='Backend Engineer'" in message
    assert "never logged" not in message


@pytest.mark.asyncio
async def test_scheduler_fantastic_title_filter_uses_existing_category_helper(monkeypatch):
    """The scheduler must resolve the title helper before processing a feed row."""
    from app.job_ingestion import scheduler

    class Client:
        config = types.SimpleNamespace(
            countries=("India", "United States", "Canada", "Australia")
        )
        last_fetch_stats = {"fetched": 1, "pages_requested": 1, "requests_made": 1}

        async def fetch_active_ats(self):
            return [_record(title="AI Engineer")]

        async def fetch_active_job_boards(self):
            return []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def rollback(self):
            pass

    async def lookup(*_args):
        return None

    async def upsert(*_args, **_kwargs):
        pass

    monkeypatch.setenv("FANTASTIC_ENABLED", "true")
    monkeypatch.setattr(
        "app.job_ingestion.connectors.fantastic.FantasticClient", Client
    )
    monkeypatch.setattr(scheduler, "_get_session_local", lambda: Session)
    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.find_existing_ats_job_by_id_or_url",
        lookup,
    )
    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.upsert_ats_job", upsert
    )

    result = await scheduler.sync_fantastic_jobs()

    assert result["accepted_total"] == 1
    assert result["rejected_title"] == 0


@pytest.mark.asyncio
async def test_scheduler_enforces_independent_500_job_feed_budgets(monkeypatch):
    """Both feeds retain independent 500-job allocations and run once."""
    from app.job_ingestion import scheduler

    calls = []

    class Client:
        config = types.SimpleNamespace(
            countries=("India", "United States", "Canada", "Australia")
        )
        last_fetch_stats = {"fetched": 501, "pages_requested": 1, "requests_made": 1}

        async def fetch_active_ats(self):
            calls.append("active-ats")
            return [
                _record(
                    id=f"ats-{index}",
                    organization=f"Acme ATS {index}",
                    title="AI Engineer",
                    url=f"https://jobs.example/ats-{index}",
                )
                for index in range(251)
            ]

        async def fetch_active_job_boards(self):
            calls.append("active-jb")
            return [
                _record(
                    id=f"jb-{index}",
                    organization=f"Acme JB {index}",
                    title="AI Engineer",
                    url=f"https://jobs.example/jb-{index}",
                )
                for index in range(251)
            ]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def rollback(self):
            pass

    async def lookup(*_args):
        return None

    async def extract(job):
        return job

    async def upsert(*_args, **_kwargs):
        pass

    monkeypatch.setenv("FANTASTIC_ENABLED", "true")
    monkeypatch.setattr(
        "app.job_ingestion.connectors.fantastic.FantasticClient", Client
    )
    monkeypatch.setattr(scheduler, "_get_session_local", lambda: Session)
    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.find_existing_ats_job_by_id_or_url",
        lookup,
    )
    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.upsert_ats_job", upsert
    )
    monkeypatch.setattr(
        "app.job_ingestion.job_skill_extraction.extract_missing_job_skills", extract
    )

    result = await scheduler.sync_fantastic_jobs()

    assert calls == ["active-ats", "active-jb"]
    assert result["accepted_total"] == 500
    assert result["accepted_budget"] == 500
    assert result["feeds"]["active-ats"]["accepted_total"] == 250
    assert result["feeds"]["active-jb"]["accepted_total"] == 250
    assert result["feeds"]["active-ats"]["budget_exhausted"] is True
    assert result["feeds"]["active-jb"]["budget_exhausted"] is True

import json
import os
import sys
from types import ModuleType

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.job_ingestion import scheduler


@pytest.fixture(autouse=True)
def enable_ats_providers_for_scheduler_tests(monkeypatch):
    for provider in ("greenhouse", "lever", "ashby", "workable"):
        monkeypatch.setenv(f"{provider.upper()}_ENABLED", "true")


from app.job_ingestion.job_ingestion_service import upsert_ats_job  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_embedding_and_qdrant(monkeypatch):
    """Keep URL-sync unit tests independent of configured external services."""
    embedding = ModuleType("app.job_ingestion.embedding_service")
    embedding.generate_job_embedding = lambda job: [0.0] * 384
    embedding.build_job_text = lambda job: str(job)
    qdrant = ModuleType("app.job_ingestion.qdrant_service")
    qdrant.ensure_collection = lambda: None
    qdrant.upsert_job_embedding = lambda *args, **kwargs: True
    qdrant.delete_job_embedding = lambda *args, **kwargs: True
    monkeypatch.setitem(sys.modules, "app.job_ingestion.embedding_service", embedding)
    monkeypatch.setitem(sys.modules, "app.job_ingestion.qdrant_service", qdrant)


class FakeResult:
    def __init__(self, rows=None):
        self._rows = rows or []

    def first(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def mappings(self):
        return self

    def scalar_one(self):
        row = self.first()
        if row is None:
            raise AssertionError("scalar_one() called with no rows")
        if isinstance(row, dict):
            if "id" in row:
                return row["id"]
            return next(iter(row.values()))
        return row[0]


class FakeSession:
    def __init__(self, state):
        self.state = state
        self.execute_calls = []
        self.commit_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, statement, params=None):
        sql = str(statement)
        params = params or {}
        sql_lower = " ".join(sql.lower().split())
        self.execute_calls.append((sql, params))

        if (
            "from job_descriptions" in sql_lower
            and "select id, job_url, description" in sql_lower
        ):
            row = self.state["job_row"]
            if (
                row
                and row["ats_type"] == params["ats_type"]
                and row["ats_job_id"] == params["ats_job_id"]
            ):
                return FakeResult(
                    [
                        (
                            row["id"],
                            row["job_url"],
                            row["description"],
                            row.get("requirements"),
                            row.get("skills", []),
                            row.get("skills_required", []),
                            row.get("experience_required"),
                            row.get("salary_range"),
                            row.get("employment_type"),
                            row.get("structured_data", {}),
                            row["ats_type"],
                            row["ats_job_id"],
                        )
                    ]
                )
            return FakeResult([])

        if (
            "from job_descriptions" in sql_lower
            and "select id, ats_job_id, ats_type, title" in sql_lower
        ):
            row = self.state.get("job_row")
            return FakeResult([row] if row else [{"id": params.get("id")}])

        if "update job_descriptions" in sql_lower:
            # Existing ATS rows are intentionally refreshed on every
            # successful observation. Identity fields remain immutable, while
            # provider metadata and lifecycle timestamps are updated.
            for field in (
                "title =",
                "location =",
                "department =",
                "updated_at =",
                "last_synced_at =",
            ):
                assert field in sql_lower, (
                    f"Expected active-job refresh missing from SQL: {field}"
                )
            for field in (
                "company_name =",
                "agency_id =",
                "company_registry_id =",
                "ats_job_id =",
                "ats_type =",
            ):
                assert field not in sql_lower, (
                    f"Identity field must not be updated: {field}"
                )

            row = self.state["job_row"]
            assert row is not None, (
                "UPDATE job_descriptions executed without an existing row"
            )
            if params.get("job_url") and not row["job_url"]:
                row["job_url"] = params["job_url"]
            if params.get("refresh_description"):
                row["description"] = params["description"]
            for field in ("title", "location", "department", "employment_type"):
                if params.get(field) is not None and str(params[field]).strip():
                    row[field] = params[field]
            row["is_active"] = True
            row["status"] = "active"
            row["job_status"] = "active"
            row["updated_at"] = "updated-now"
            row["last_synced_at"] = "synced-now"
            self.state["update_statements"].append((sql, params))
            return FakeResult([])

        if (
            "from company_registry" in sql_lower
            and "select id, company_name, ats_type, identifier" in sql_lower
        ):
            return FakeResult(
                [
                    {
                        "id": "company-1",
                        "company_name": "Jumio",
                        "ats_type": "greenhouse",
                        "identifier": "jumio",
                    }
                ]
            )

            if "from company_registry" in sql_lower and "select id" in sql_lower:
                return FakeResult([("company-1",)])

            if (
                "from job_descriptions" in sql_lower
                and "select id, ats_job_id" in sql_lower
            ):
                row = self.state["job_row"]
                if (
                    row
                    and row["ats_type"] == params.get("ats_type")
                    and row["ats_job_id"] not in self.state.get("seen_ids", set())
                ):
                    return FakeResult([(row["id"], row["ats_job_id"])])
                return FakeResult([])

            if "update job_descriptions" in sql_lower:
                self.state["job_row"]["is_active"] = False
                self.state["job_row"]["status"] = "closed"
                self.state["job_row"]["job_status"] = "closed"
                return FakeResult([])

            if "update candidate_job_recommendations" in sql_lower:
                self.state["recommendations_hidden"] = True
                return FakeResult([])

        if "update company_registry" in sql_lower:
            self.state["company_registry_updated"] = True
            return FakeResult([])

        if "insert into job_descriptions" in sql_lower:
            self.state["insert_called"] = True
            return FakeResult([("new-job-id",)])

        if "insert into job_change_events" in sql_lower:
            return FakeResult([])

        if "update job_change_events" in sql_lower:
            return FakeResult([])

        raise AssertionError(f"Unexpected SQL: {sql}")

    async def commit(self):
        self.commit_count += 1

    async def rollback(self):
        return None


class SessionFactory:
    def __init__(self, state):
        self.state = state

    def __call__(self):
        return FakeSession(self.state)


def _base_existing_row(job_url):
    return {
        "id": "existing-job-id",
        "ats_type": "greenhouse",
        "ats_job_id": "ats-123",
        "job_url": job_url,
        "title": "Original Title",
        "description": "Original description",
        "location": "Original location",
        "salary_range": "100000-120000",
        "company_name": "Jumio",
        "department": "Engineering",
        "employment_type": "Full-time",
        "updated_at": "original-updated-at",
        "last_synced_at": "original-last-synced",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "existing_url,incoming_url,should_fill_url",
    [
        (None, "https://example.com/new", True),
        (None, "not-a-url", False),
        ("https://example.com/existing", "https://example.com/new", False),
        (None, None, False),
    ],
)
async def test_upsert_ats_job_refreshes_metadata_and_only_fills_missing_url(
    monkeypatch, existing_url, incoming_url, should_fill_url
):
    state = {
        "job_row": _base_existing_row(existing_url),
        "update_statements": [],
        "company_registry_updated": False,
        "insert_called": False,
    }

    async def fail_async_if_called(*args, **kwargs):
        raise AssertionError("Unexpected async dependency called for existing ATS job")

    def fail_sync_if_called(*args, **kwargs):
        raise AssertionError("Unexpected sync dependency called for existing ATS job")

    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.get_or_create_ats_agency",
        fail_async_if_called,
    )

    session_factory = SessionFactory(state)
    async with session_factory() as db:
        job_id = await upsert_ats_job(
            db,
            {
                "ats_type": "greenhouse",
                "ats_job_id": "ats-123",
                "company_name": "Jumio",
                "title": "New Title",
                "description": "New description",
                "location": "New location",
                "salary_range": "200000-250000",
                "department": "Product",
                "employment_type": "Contract",
                "job_url": incoming_url,
            },
        )

    assert job_id == "existing-job-id"
    assert state["job_row"]["title"] == "New Title"
    assert state["job_row"]["description"] == "Original description"
    assert state["job_row"]["location"] == "New location"
    # Source metadata is deliberately refreshed; identity and core display
    # fields remain stable for an existing ATS record.
    assert state["job_row"]["company_name"] == "Jumio"
    assert state["job_row"]["department"] == "Product"
    assert state["job_row"]["employment_type"] == "Contract"

    # Every observed ATS row is synced so fields introduced in newer
    # normalizers can backfill historical records; only URL replacement stays
    # conservative.
    if should_fill_url:
        assert state["job_row"]["job_url"] == incoming_url
    else:
        assert state["job_row"]["job_url"] == existing_url
    assert state["job_row"]["updated_at"] == "updated-now"
    assert state["job_row"]["last_synced_at"] == "synced-now"
    assert len(state["update_statements"]) == 1


@pytest.mark.asyncio
async def test_upsert_ats_job_refreshes_a_historically_truncated_jd(monkeypatch):
    state = {
        "job_row": _base_existing_row("https://example.com/existing"),
        "update_statements": [],
        "company_registry_updated": False,
        "insert_called": False,
    }
    state["job_row"]["description"] = "Role overview only."
    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.get_or_create_ats_agency",
        lambda *args: None,
    )

    async with SessionFactory(state)() as db:
        job_id = await upsert_ats_job(
            db,
            {
                "ats_type": "greenhouse",
                "ats_job_id": "ats-123",
                "company_name": "Jumio",
                "description": "Role overview only.\nRequired Qualifications\nPython\nTerraform",
                "job_url": "https://example.com/existing",
            },
        )

    assert job_id == "existing-job-id"
    assert "Required Qualifications" in state["job_row"]["description"]
    assert len(state["update_statements"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "incoming", "should_refresh"),
    [
        ("short", "a longer replacement", True),
        ("same", "diff", True),
        ("a better stored description", "short", False),
    ],
)
async def test_description_refresh_preserves_quality_without_losing_equal_length_revisions(
    monkeypatch, stored, incoming, should_refresh
):
    state = {
        "job_row": _base_existing_row("https://example.com/existing"),
        "update_statements": [],
        "company_registry_updated": False,
        "insert_called": False,
    }
    state["job_row"]["description"] = stored
    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.get_or_create_ats_agency",
        lambda *args: None,
    )

    async with SessionFactory(state)() as db:
        await upsert_ats_job(
            db,
            {
                "ats_type": "greenhouse",
                "ats_job_id": "ats-123",
                "company_name": "Jumio",
                "description": incoming,
                "job_url": "https://example.com/existing",
            },
        )

    assert state["update_statements"][0][1]["refresh_description"] is should_refresh
    assert state["job_row"]["description"] == (incoming if should_refresh else stored)
    metadata = json.loads(state["update_statements"][0][1]["structured_data"])
    from app.job_ingestion.job_ingestion_service import description_fingerprint

    assert metadata["description_extraction_fingerprint"] == description_fingerprint(
        incoming
    )


@pytest.mark.asyncio
async def test_existing_job_update_types_job_url_and_preserves_experience_required(
    monkeypatch,
):
    state = {
        "job_row": _base_existing_row(None),
        "update_statements": [],
        "company_registry_updated": False,
        "insert_called": False,
    }
    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.get_or_create_ats_agency",
        lambda *args: None,
    )

    async with SessionFactory(state)() as db:
        job_id = await upsert_ats_job(
            db,
            {
                "ats_type": "greenhouse",
                "ats_job_id": "ats-123",
                "company_name": "Jumio",
                "description": "Updated description",
                "requirements": "Python and SQL",
                "job_url": "https://example.com/new",
                "experience_required": "5+ years",
                "skills_required": ["Python", "SQL"],
                "skills": ["Python"],
                "structured_data": {"source": "test"},
                "employment_type": None,
            },
        )

    assert job_id == "existing-job-id"
    sql, params = state["update_statements"][0]
    assert "CAST(:job_url AS TEXT)" in sql
    assert "CAST(:refresh_description AS BOOLEAN)" in sql
    assert "CAST(:requirements AS TEXT)" in sql
    assert "CAST(:employment_type AS VARCHAR)" in sql
    assert "CAST(:remote_policy AS VARCHAR)" in sql
    assert "CAST(:experience_level AS VARCHAR)" in sql
    assert "CAST(:experience_required AS TEXT)" in sql
    assert "CAST(:salary_range AS TEXT)" in sql
    assert "CAST(:skills_required AS json)" in sql
    assert "CAST(:skills AS json)" in sql
    assert "CAST(:structured_data AS json)" in sql
    assert "CAST(:created_at AS TIMESTAMPTZ)" in sql
    assert "CAST(:id AS UUID)" in sql
    assert params["job_url"] == "https://example.com/new"
    assert params["requirements"] == "Python and SQL"
    assert params["experience_required"] == "5+ years"
    assert params["skills_required"] == '["Python", "SQL"]'
    assert params["skills"] == '["Python"]'
    structured_data = json.loads(params["structured_data"])
    assert structured_data["source"] == "test"
    assert "description_extraction_fingerprint" in structured_data


@pytest.mark.asyncio
async def test_existing_job_update_types_all_nullable_parameters(monkeypatch):
    """Every nullable UPDATE bind has a server-side type when asyncpg sees NULL."""
    state = {
        "job_row": _base_existing_row(None),
        "update_statements": [],
        "company_registry_updated": False,
        "insert_called": False,
    }
    state["job_row"]["ats_job_id"] = "ats-nullable"
    state["job_row"]["ats_type"] = "lever"

    async def no_agency(*args):
        return None

    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.get_or_create_ats_agency", no_agency
    )

    async with SessionFactory(state)() as db:
        await upsert_ats_job(
            db,
            {
                "ats_type": "lever",
                "ats_job_id": "ats-nullable",
                "company_name": "Jumio",
                "description": "Same length",
                "job_url": None,
                "employment_type": None,
                "remote_policy": None,
                "experience_required": None,
                "experience_level": None,
                "salary_range": None,
                "requirements": None,
                "created_at": None,
                "skills_required": None,
                "skills": None,
                "structured_data": None,
            },
        )

    sql, params = state["update_statements"][0]
    for parameter in (
        "job_url",
        "requirements",
        "employment_type",
        "remote_policy",
        "experience_level",
        "experience_required",
        "salary_range",
        "skills_required",
        "skills",
        "structured_data",
        "created_at",
        "id",
    ):
        assert f":{parameter}" in sql
    assert params["employment_type"] is None
    assert params["experience_required"] is None
    assert params["created_at"] is None


@pytest.mark.asyncio
async def test_scheduler_does_not_pre_skip_existing_ats_jobs(monkeypatch):
    state = {
        "job_row": _base_existing_row("https://example.com/existing"),
        "update_statements": [],
        "company_registry_updated": False,
        "insert_called": False,
    }

    class FakeCollector:
        def collect_company_jobs(self, ats_type, identifier, company_name):
            assert ats_type == "greenhouse"
            assert identifier == "jumio"
            assert company_name == "Jumio"
            return [
                {
                    "ats_type": "greenhouse",
                    "ats_job_id": "ats-123",
                    "company_name": "Jumio",
                    "title": "New Title",
                    "description": "New description",
                    "location": "New location",
                    "salary_range": "200000-250000",
                    "department": "Product",
                    "employment_type": "Contract",
                    "job_url": "https://example.com/new",
                }
            ]

    extracted = []

    async def fake_extract(job):
        extracted.append(job["ats_job_id"])
        return job

    async def fake_upsert(db, job, **_kwargs):
        state["upsert_called"] = state.get("upsert_called", 0) + 1
        state.setdefault("seen_ids", set()).add(job["ats_job_id"])
        assert job["ats_job_id"] == "ats-123"
        return "existing-job-id"

    class SchedulerSessionFactory:
        def __call__(self):
            return SchedulerFakeSession(state)

    class SchedulerFakeSession(FakeSession):
        async def execute(self, statement, params=None):
            sql = str(statement)
            sql_lower = " ".join(sql.lower().split())
            self.execute_calls.append((sql, params or {}))

            if (
                "from company_registry" in sql_lower
                and "select id, company_name, ats_type, identifier" in sql_lower
            ):
                return FakeResult(
                    [
                        {
                            "id": "company-1",
                            "company_name": "Jumio",
                            "ats_type": "greenhouse",
                            "identifier": "jumio",
                        }
                    ]
                )

            if (
                "from job_descriptions" in sql_lower
                and "select id, ats_job_id" in sql_lower
            ):
                return FakeResult([])

            if (
                "update job_descriptions" in sql_lower
                or "update candidate_job_recommendations" in sql_lower
            ):
                return FakeResult([])

            if "update company_registry" in sql_lower:
                self.state["company_registry_updated"] = True
                return FakeResult([])

            raise AssertionError(f"Unexpected scheduler SQL: {sql}")

    monkeypatch.setattr(
        "app.job_ingestion.collect_jobs.JobCollector", lambda: FakeCollector()
    )
    monkeypatch.setattr(
        scheduler, "_get_session_local", lambda: SchedulerSessionFactory()
    )
    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.upsert_ats_job", fake_upsert
    )

    async def no_existing(*_args):
        return None

    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.find_existing_ats_job", no_existing
    )
    monkeypatch.setattr(
        "app.job_ingestion.job_skill_extraction.extract_missing_job_skills",
        fake_extract,
    )

    await scheduler.sync_jobs()

    assert state.get("upsert_called") == 1
    assert extracted == ["ats-123"]
    assert state["company_registry_updated"] is True


@pytest.mark.asyncio
async def test_scheduler_continues_after_a_single_job_failure(monkeypatch):
    state = {"rollback_count": 0, "company_registry_updated": False}

    class Collector:
        def collect_company_jobs(self, *_):
            return [
                {"ats_type": "ashby", "ats_job_id": "bad", "title": "Bad"},
                {"ats_type": "ashby", "ats_job_id": "good", "title": "Good"},
            ]

    class Session(FakeSession):
        async def execute(self, statement, params=None):
            sql = " ".join(str(statement).lower().split())
            if (
                "from company_registry" in sql
                and "select id, company_name, ats_type, identifier" in sql
            ):
                return FakeResult(
                    [
                        {
                            "id": "company-1",
                            "company_name": "Acme",
                            "ats_type": "ashby",
                            "identifier": "acme",
                        }
                    ]
                )
            if "update company_registry" in sql:
                state["company_registry_updated"] = True
                return FakeResult()
            raise AssertionError(f"Unexpected scheduler SQL: {sql}")

        async def rollback(self):
            state["rollback_count"] += 1

    async def fake_upsert(_, job, **_kwargs):
        if job["ats_job_id"] == "bad":
            raise ValueError("invalid timestamp")
        state["good_job_upserted"] = True
        return "good-id"

    monkeypatch.setattr(
        "app.job_ingestion.collect_jobs.JobCollector", lambda: Collector()
    )
    monkeypatch.setattr(scheduler, "_get_session_local", lambda: lambda: Session(state))
    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.upsert_ats_job", fake_upsert
    )

    async def no_existing(*_args):
        return None

    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.find_existing_ats_job", no_existing
    )

    await scheduler.sync_jobs()

    assert state["good_job_upserted"] is True
    assert state["rollback_count"] == 1
    assert state["company_registry_updated"] is False


@pytest.mark.asyncio
async def test_provider_404_does_not_stop_other_company_sync(monkeypatch):
    state = {"synced": []}

    class Collector:
        def collect_company_jobs(self, ats_type, identifier, company_name):
            if company_name == "Broken board":
                raise RuntimeError("Workable returned HTTP 404")
            return [
                {
                    "ats_type": "ashby",
                    "ats_job_id": "good",
                    "company_name": company_name,
                    "title": "Good",
                }
            ]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, statement, params=None):
            sql = " ".join(str(statement).lower().split())
            if "select id, company_name, ats_type, identifier" in sql:
                return FakeResult(
                    [
                        {
                            "id": "broken",
                            "company_name": "Broken board",
                            "ats_type": "workable",
                            "identifier": "gone",
                        },
                        {
                            "id": "good",
                            "company_name": "Healthy board",
                            "ats_type": "ashby",
                            "identifier": "healthy",
                        },
                    ]
                )
            if "update company_registry" in sql:
                return FakeResult()
            raise AssertionError(sql)

        async def commit(self):
            pass

    async def upsert(_, job, **_kwargs):
        state["synced"].append(job["company_name"])

    monkeypatch.setattr(
        "app.job_ingestion.collect_jobs.JobCollector", lambda: Collector()
    )
    monkeypatch.setattr(scheduler, "_get_session_local", lambda: lambda: Session())
    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.upsert_ats_job", upsert
    )

    async def no_existing(*_args):
        return None

    monkeypatch.setattr(
        "app.job_ingestion.job_ingestion_service.find_existing_ats_job", no_existing
    )
    await scheduler.sync_jobs()
    assert state["synced"] == ["Healthy board"]

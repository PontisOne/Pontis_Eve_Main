"""The recruiter gives the job URL, and that is what candidates apply on."""

import uuid

import pytest
from app.recruiter import router
from fastapi import HTTPException
from pydantic import ValidationError

AGENCY = str(uuid.uuid4())
JOB_URL = "https://acme.example/careers/42?ref=eve"


class _Result:
    def __init__(self, row):
        self.row = row

    def first(self):
        return self.row

    def mappings(self):
        return self


@pytest.fixture
def executed(monkeypatch):
    log = []

    class Db:
        async def execute(self, statement, params=None):
            sql = " ".join(str(statement).split())
            log.append((sql, params or {}))
            if "FROM agencies" in sql:
                return _Result((AGENCY,))
            if sql.startswith("UPDATE job_descriptions"):
                return _Result({"id": params["job_id"], "job_url": params["job_url"]})
            return _Result(None)

        async def commit(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    async def done(*_args, **_kwargs):
        return None

    monkeypatch.setattr(router, "SessionLocal", Db)
    monkeypatch.setattr(router, "_claims", lambda _token: {})
    monkeypatch.setattr(router, "load_persisted_job_for_embedding", done)
    monkeypatch.setattr(router, "enqueue_indexing_work", done)
    monkeypatch.setenv("PONTIS_RECRUITER_AGENCY_ID", AGENCY)
    monkeypatch.setenv("FRONTEND_URL", "https://eve.example")
    return log


def _job(**changes):
    fields = {
        "title": "Data Analyst",
        "company_name": "Acme",
        "description": "Text",
        "job_url": JOB_URL,
    }
    return router.JobIn(**{**fields, **changes})


async def _save(job, job_id=None):
    if job_id:
        return await router.update_job(job_id, job, eve_recruiter_session="t")
    return await router.create_job(job, eve_recruiter_session="t", idempotency_key="k")


@pytest.mark.asyncio
@pytest.mark.parametrize("job_id", [None, str(uuid.uuid4())])
async def test_the_given_url_is_stored(executed, job_id):
    saved = await _save(_job(job_url=f"  {JOB_URL} "), job_id)
    assert saved["job_url"] == JOB_URL
    stored = [params["job_url"] for _, params in executed if "job_url" in params]
    assert stored == [JOB_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize("job_id", [None, str(uuid.uuid4())])
@pytest.mark.parametrize(
    "url",
    [
        "",
        "acme.example/careers/42",
        "javascript:alert(1)",
        "ftp://acme.example/42",
        "https://",
        "https://[bad",
        "https://acme.example/a job",
        "https://eve.example/?job_id=1",
    ],
)
async def test_an_unusable_url_is_refused_before_saving(executed, job_id, url):
    with pytest.raises(HTTPException) as error:
        await _save(_job(job_url=url), job_id)
    assert error.value.status_code == 400
    assert executed == []


def test_the_url_is_required():
    with pytest.raises(ValidationError):
        router.JobIn(title="A", company_name="B", description="C")

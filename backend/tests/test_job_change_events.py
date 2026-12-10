import asyncio
from pathlib import Path

from app.job_ingestion import job_change_events as events


def _job(**overrides):
    value = {
        "title": "Backend Engineer",
        "description": "Build APIs",
        "requirements": "Python",
        "skills": ["Python"],
        "skills_required": ["Python"],
        "location": "Remote",
        "employment_type": "Full-time",
        "experience_required": "2 years",
        "remote": True,
        "remote_policy": "remote",
        "experience_level": "mid",
        "salary_range": "$100k",
        "opportunity_type": "jobs",
        "is_active": True,
        "status": "active",
        "job_status": "active",
    }
    value.update(overrides)
    return value


def test_new_job_is_created_event():
    changed = events.meaningful_changed_fields(None, _job())
    assert events.event_type_for_change(None, _job(), changed) == "job_created"


def test_meaningful_update_and_unchanged_update():
    before = _job()
    after = _job(description="Build resilient APIs")
    changed = events.meaningful_changed_fields(before, after)
    assert "description" in changed
    assert events.event_type_for_change(before, after, changed) == "job_updated"
    assert events.meaningful_changed_fields(before, before) == []
    assert events.event_type_for_change(before, before, []) is None


def test_activation_and_deactivation_events():
    inactive = _job(is_active=False, status="closed", job_status="closed")
    active = _job()
    activated = events.meaningful_changed_fields(inactive, active)
    deactivated = events.meaningful_changed_fields(active, inactive)
    assert events.event_type_for_change(inactive, active, activated) == "job_activated"
    assert events.event_type_for_change(active, inactive, deactivated) == "job_deactivated"


def test_migration_declares_idempotent_event_uniqueness():
    migration = Path(__file__).parents[1] / "migrations" / "20261209_job_change_events.sql"
    source = migration.read_text(encoding="utf-8")
    assert "UNIQUE (job_id, job_revision, event_type)" in source
    assert "ON CONFLICT (job_id, job_revision, event_type) DO NOTHING" in (
        Path(__file__).parents[1] / "app" / "job_ingestion" / "job_change_events.py"
    ).read_text(encoding="utf-8")


class _Result:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def fetchall(self):
        return self._rows


class _Db:
    def __init__(self, result=None):
        self.sql = []
        self.result = result or _Result([("event-1",)])
        self.commits = 0

    async def execute(self, statement, params=None):
        self.sql.append((str(statement), params))
        return self.result

    async def commit(self):
        self.commits += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


def test_processor_does_not_complete_until_indexing_succeeds(monkeypatch):
    db = _Db(_Result([]))
    monkeypatch.setenv("JOB_INDEXING_DURABLE_ENABLED", "true")
    assert asyncio.run(events.process_job_change_events(lambda: db)) == 0
    assert "job_indexing_work" in db.sql[0][0]
    assert db.commits == 1


def test_failed_event_processing_is_requeued(monkeypatch):
    db = _Db(_Result([("event-1",)]))
    assert asyncio.run(events.requeue_failed_job_change_events(lambda: db)) == 1
    assert "status = 'pending_indexing'" in db.sql[0][0]

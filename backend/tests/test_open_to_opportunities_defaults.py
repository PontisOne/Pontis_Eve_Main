from pathlib import Path
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server


class _Mappings:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _Result:
    def __init__(self, row=None):
        self.row = row

    def mappings(self):
        return _Mappings(self.row)


class _Session:
    def __init__(self, existing=None):
        self.existing = existing
        self.calls = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.calls.append((sql, params or {}))
        if "SELECT id, preferred_roles" in sql:
            return _Result(self.existing)
        return _Result()


@pytest.mark.asyncio
async def test_new_preference_record_explicitly_defaults_open_to_opportunities_true():
    db = _Session()

    await server._upsert_candidate_preferences(
        "candidate-1", {"preferred_roles": ["Engineer"]}, db=db
    )

    insert_sql, params = db.calls[-1]
    assert "open_to_opportunities" in insert_sql
    assert params["open_to_opportunities"] is True


@pytest.mark.parametrize("existing_value", [False, True])
@pytest.mark.asyncio
async def test_profile_persistence_preserves_existing_opportunity_preference(existing_value):
    db = _Session(
        {
            "preferred_roles": [],
            "preferred_locations": [],
            "preferred_industries": [],
            "employment_types": [],
            "remote_preference": None,
            "expected_salary": None,
            "willing_to_relocate": None,
            "open_to_opportunities": existing_value,
            "notice_period": None,
        }
    )

    await server._upsert_candidate_preferences(
        "candidate-1", {"preferred_roles": ["Engineer"]}, db=db
    )

    update_sql, params = db.calls[-1]
    assert "UPDATE candidate_preferences" in update_sql
    assert "open_to_opportunities" not in update_sql
    assert "open_to_opportunities" not in params


@pytest.mark.parametrize("value", [False, True])
@pytest.mark.asyncio
async def test_explicit_opportunity_preference_updates_existing_record(value):
    db = _Session(
        {
            "preferred_roles": [],
            "preferred_locations": [],
            "preferred_industries": [],
            "employment_types": [],
            "remote_preference": None,
            "expected_salary": None,
            "willing_to_relocate": None,
            "open_to_opportunities": not value,
            "notice_period": None,
        }
    )

    await server._upsert_candidate_preferences(
        "candidate-1",
        {"preferred_roles": [], "open_to_opportunities": value},
        db=db,
    )

    update_sql, params = db.calls[-1]
    assert "open_to_opportunities = :open_to_opportunities" in update_sql
    assert params["open_to_opportunities"] is value


def test_migration_changes_only_the_new_row_default():
    migration = Path(__file__).parents[1] / "migrations" / (
        "20261210_candidate_open_to_opportunities_default.sql"
    )
    text = migration.read_text(encoding="utf-8")

    assert "ALTER COLUMN open_to_opportunities SET DEFAULT TRUE" in text
    assert "UPDATE candidate_preferences" not in text
    assert "DROP NOT NULL" not in text


def test_signup_and_job_search_creation_paths_set_true():
    auth_source = Path(__file__).parents[1].joinpath("app", "auth", "service.py").read_text(
        encoding="utf-8"
    )
    jobs_source = Path(__file__).parents[1].joinpath("app", "jobs", "router.py").read_text(
        encoding="utf-8"
    )

    assert auth_source.count("await _insert_default_candidate_preferences(db, candidate_id)") == 3
    assert "open_to_opportunities,\n                     created_at" in jobs_source
    assert "VALUES\n                    (:id, :cid, :status, TRUE" in jobs_source

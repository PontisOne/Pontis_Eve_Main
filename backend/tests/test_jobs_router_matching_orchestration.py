import asyncio
from datetime import date, datetime, UTC

import server


class _Result:
    def __init__(self, rows=(), scalar=None):
        self.rows = list(rows)
        self.scalar_value = scalar

    def scalar(self):
        return self.scalar_value

    def fetchall(self):
        return self.rows

    def mappings(self):
        return self

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def first(self):
        return self.rows[0] if self.rows else None


class _Session:
    def __init__(self, state):
        self.state = state

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, statement, params=None):
        query = str(statement)
        if "FROM candidate_recommendation_batches" in query:
            return _Result(
                [
                    {
                        "id": "batch-1",
                        "candidate_id": "candidate",
                        "snapshot_revision": 0,
                        "snapshot_hash": "a" * 64,
                        "refresh_correlation_id": "rfr-test",
                        "status": "committed",
                        "generated_at": datetime.now(UTC),
                    }
                ]
            )
        if "FROM candidate_recommendation_refresh_retries" in query:
            return _Result()
        if "FROM candidates" in query and "last_full_recommendation_refresh_at" in query:
            return _Result([{"last_full_recommendation_refresh_at": datetime.now(UTC), "matching_profile_revision": 0, "last_full_recommendation_revision": 0}])
        if "SELECT COUNT(*)" in query:
            return _Result(scalar=0)
        if "SELECT cjr.id" in query:
            return _Result([(job_id,) for job_id, _hidden in self.state["recommendations"]])
        if "cjr.id AS rec_id" in query:
            return _Result([
                {"rec_id": job_id, "job_id": job_id, "match_score": 0.9, "recommendation_rank": index,
                 "match_reason": None, "tracked_at": None, "applied_at": None, "hidden_at": None,
                 "viewed_at": None, "application_status": None, "application_agency_id": None,
                 "application_job_role": None, "title": job_id, "company_name": "Company",
                 "location": "Remote", "salary_range": None, "employment_type": "Full-time",
                 "remote_policy": "remote", "experience_level": None, "experience_required": None,
                 "created_at": None, "skills_required": [], "description": "A job",
                 "requirements": "Python", "skills": ["Python"], "company_logo_url": None,
                 "job_url": "https://example.com/job", "opportunity_type": "jobs"}
                for index, (job_id, _hidden) in enumerate(self.state["recommendations"], 1)
            ])
        return _Result()

    async def commit(self):
        return None


class _SessionFactory:
    def __init__(self, state):
        self.state = state

    def __call__(self):
        return _Session(self.state)


def test_jobs_router_uses_trigger_matching_for_required_refresh(monkeypatch):
    state = {
        "recommendations": [("old", False)],
        "access": {("candidate", "old", date(2026, 9, 16))},
    }
    triggered = []
    direct_refreshes = []

    async def trigger(candidate_id):
        triggered.append(candidate_id)
        state["recommendations"].extend([("new-1", False), ("new-2", False)])
        return True

    async def direct_refresh(*_args, **_kwargs):
        direct_refreshes.append(True)
        raise AssertionError("router called refresh_candidate_job_matches directly")

    monkeypatch.setattr(server, "_trigger_matching", trigger)

    monkeypatch.setattr(server, "_get_candidate_row", lambda _id: _candidate())
    monkeypatch.setattr(server, "_effective_profile_strength_percent", lambda *_args: _strength())
    monkeypatch.setattr(server._jobs_router_module, "_roles_are_open", lambda _candidate: True)
    monkeypatch.setattr(server, "_product_current_date", lambda: date(2026, 9, 17))
    monkeypatch.setattr(server, "SessionLocal", _SessionFactory(state))
    monkeypatch.setattr(server, "_voice_intake_completed_for_matching", lambda *_args: True)
    monkeypatch.setattr(server, "_has_active_subscription", lambda *_args: False)
    monkeypatch.setattr(server, "_authorize_candidate", lambda *_args: None)
    async def _stale_scores(*_args, **_kwargs):
        return None

    monkeypatch.setattr("candidate_job_matching_service.refresh_stale_candidate_job_scores", _stale_scores)
    monkeypatch.setattr("candidate_job_matching_service.refresh_candidate_job_matches", direct_refresh)

    async def _candidate():
        return {
            "current_role": "Software Engineer",
            "matching_profile_revision": 0,
            "last_full_recommendation_revision": 0,
            "raw_data": {"voice_intake": {"status": "completed"}},
        }

    async def _strength():
        return 90

    jobs = asyncio.run(server.get_candidate_jobs("candidate", authorization="Bearer test"))

    assert triggered == ["candidate"]
    assert direct_refreshes == []
    assert [job["id"] for job in jobs] == ["old", "new-1", "new-2"]

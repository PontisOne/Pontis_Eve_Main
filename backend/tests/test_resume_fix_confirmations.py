"""Fix My Resume save: which skills need the candidate's confirmation."""

import asyncio

import pytest

import server  # noqa: F401 - configures the jobs router's dependencies
from app.jobs import router as jobs_router


class _Saved(Exception):
    """Raised by the fake save: validation passed and the save was reached."""


@pytest.fixture
def save_route(monkeypatch):
    scoped = {"row": None}

    async def guidance(*_args, **_kwargs):
        # The job's gaps are computed from the canonical profile.
        return {"match_score": 50.0, "missing_skills": ["Docker", "Kafka"]}

    async def job_row(*_args):
        return {"skills": ["Python", "Docker", "Kafka"]}

    async def scoped_state(*_args):
        return scoped["row"]

    async def candidate_row(_cid):
        return {"skills": ["Python"], "raw_data": {}}

    async def allowed(*_args):
        return None

    async def save(_cid, _rid, updates):
        scoped["saved"] = updates
        raise _Saved

    for name, value in {
        "_authorize_candidate": lambda *_: None,
        "_get_job_match_improvement": guidance,
        "_get_job_match_improvement_row": job_row,
        "get_recommendation_resume_state": scoped_state,
        "_get_candidate_row": candidate_row,
        "_validate_resume_fix_credit_claim": allowed,
        "_candidate_profile_skills": lambda candidate: candidate["skills"],
        "classify_resume_job_skills": lambda *_: [
            {"skill": "Docker", "classification": "missing"},
            {"skill": "Kafka", "classification": "missing"},
        ],
        "_resume_editor_payload": lambda _c: {},
        "_save_recommendation_resume_updates": save,
    }.items():
        monkeypatch.setattr(jobs_router, name, value)
    return scoped


def _post(**request):
    return asyncio.run(
        jobs_router.improve_job_match(
            "cand",
            "rec",
            jobs_router.JobMatchImprovementRequest(
                fix_credit_claim_id="claim", **request
            ),
            authorization="Bearer x",
        )
    )


def test_a_skill_an_approved_change_added_needs_no_new_confirmation(save_route):
    """The second save sends the job's resume, which now has Docker in it."""
    save_route["row"] = {"parsed_resume_json": {"skills": ["Python", "Docker"]}}
    with pytest.raises(_Saved):
        # A rejected suggestion used to make this save fail with 422.
        _post(
            profile_updates={"skills": ["Python", "Docker"]},
            rejected_change_ids=["11111111-1111-4111-8111-111111111111"],
        )


def test_a_missing_skill_typed_without_confirmation_is_refused(save_route):
    with pytest.raises(jobs_router.HTTPException) as caught:
        _post(profile_updates={"skills": ["Python", "Kafka"]})
    assert caught.value.status_code == 422
    with pytest.raises(_Saved):
        _post(
            profile_updates={"skills": ["Python", "Kafka"]}, confirmed_skills=["Kafka"]
        )


def test_a_confirmation_that_is_no_longer_needed_does_not_block_the_save(save_route):
    with pytest.raises(_Saved):
        _post(profile_updates={"skills": ["Python"]}, confirmed_skills=["Rust"])


def test_stored_change_lists_sent_back_with_the_confirmations_are_ignored(save_route):
    """A reopened editor sends back the stored state, change-id lists included."""
    with pytest.raises(_Saved):
        _post(
            profile_updates={"skills": ["Python"]},
            confirmation_state={
                "rejected_change_ids": ["11111111-1111-4111-8111-111111111111"],
                "removed_change_ids": [],
                "Docker": {"status": "confirmed", "evidence": ["Used it at Acme"]},
                "Rust": {"status": "confirmed", "evidence": ["Not a gap"]},
                "Kafka": {"status": "confirmed", "evidence": []},
            },
        )
    assert save_route["saved"]["confirmation_state"] == {
        "docker": {"status": "confirmed", "evidence": ["Used it at Acme"]}
    }

import pytest

from app.chat import service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "before_value", "after_value"),
    [
        ("skills", ["Java"], ["Python"]),
        ("experience_years", 2, 4),
        ("preferred_locations", ["Delhi"], ["Pune"]),
        ("expected_salary", "10 LPA", "15 LPA"),
        ("notice_period", "60 days", "30 days"),
        ("remote_preference", "onsite", "remote"),
        ("preferred_roles", ["Java Developer"], ["Python Engineer"]),
    ],
)
async def test_matching_relevant_chat_change_schedules_below_90(
    monkeypatch, field, before_value, after_value
):
    scheduled = []
    before_raw = {"voice_intake": {"status": "completed"}}
    if field == "preferred_locations":
        before_raw[field] = before_value
    before = {
        "matching_profile_revision": 4,
        "parsing_status": "completed",
        field: before_value,
        "raw_data": before_raw,
    }
    after = {**before, "matching_profile_revision": 5, field: after_value}
    if field == "preferred_locations":
        after["raw_data"] = {**before_raw, field: after_value}

    async def profile(_candidate_id):
        return after

    async def schedule(*args, **kwargs):
        scheduled.append((args, kwargs))

    monkeypatch.setattr(service, "_get_candidate_row", profile, raising=False)
    monkeypatch.setattr(service, "_voice_intake_completed_for_matching", lambda _: True, raising=False)
    monkeypatch.setattr(service, "_schedule_matching_refresh", schedule, raising=False)

    assert await service._schedule_chat_matching_if_eligible(
        "candidate-1", {field: after_value}, before
    )
    assert scheduled[0][0][:2] == ("candidate-1", 5)


@pytest.mark.asyncio
async def test_chat_matching_is_scheduled_below_profile_threshold(monkeypatch):
    scheduled = []

    async def profile(_candidate_id):
        return {
            "matching_profile_revision": 3,
            "parsing_status": "completed",
            "raw_data": {"voice_intake": {"status": "completed"}, "preferred_locations": ["Pune"]},
        }

    async def schedule(*args, **kwargs):
        scheduled.append((args, kwargs))

    monkeypatch.setattr(service, "_get_candidate_row", profile, raising=False)
    monkeypatch.setattr(service, "_voice_intake_completed_for_matching", lambda _: True, raising=False)
    monkeypatch.setattr(service, "_schedule_matching_refresh", schedule, raising=False)

    assert await service._schedule_chat_matching_if_eligible(
        "candidate-1", {"preferred_locations": ["Pune"]}
    )
    assert scheduled[0][0][:2] == ("candidate-1", 3)


@pytest.mark.asyncio
async def test_chat_matching_schedules_first_crossing_and_relevant_refresh(monkeypatch):
    scheduled = []
    current = {
        "matching_profile_revision": 8,
        "parsing_status": "completed",
        "raw_data": {"voice_intake": {"status": "completed"}, "preferred_locations": ["Pune"]},
    }

    async def profile(_candidate_id):
        return current

    async def schedule(*args, **kwargs):
        scheduled.append((args, kwargs))

    before = {
        "matching_profile_revision": 7,
        "parsing_status": "completed",
        "raw_data": {"voice_intake": {"status": "completed"}, "preferred_locations": ["Delhi"]},
    }
    monkeypatch.setattr(service, "_get_candidate_row", profile, raising=False)
    monkeypatch.setattr(service, "_voice_intake_completed_for_matching", lambda _: True, raising=False)
    monkeypatch.setattr(service, "_schedule_matching_refresh", schedule, raising=False)

    assert await service._schedule_chat_matching_if_eligible(
        "candidate-1", {"preferred_locations": ["Pune"]}, before
    )
    assert scheduled[0][0][:2] == ("candidate-1", 8)
    assert scheduled[0][1]["immediate"] is True

    scheduled.clear()
    before = current.copy()
    assert not await service._schedule_chat_matching_if_eligible(
        "candidate-1", {"name": "Ada"}, before
    )
    assert scheduled == []


@pytest.mark.asyncio
async def test_matching_schedule_failure_does_not_fail_chat_turn(monkeypatch):
    async def profile(_candidate_id):
        return {
            "matching_profile_revision": 1,
            "parsing_status": "completed",
            "raw_data": {"voice_intake": {"status": "completed"}, "skills": ["Python"]},
        }

    async def schedule(*_args, **_kwargs):
        raise RuntimeError("retry queue unavailable")

    monkeypatch.setattr(service, "_get_candidate_row", profile, raising=False)
    monkeypatch.setattr(service, "_voice_intake_completed_for_matching", lambda _: True, raising=False)
    monkeypatch.setattr(service, "_schedule_matching_refresh", schedule, raising=False)

    assert await service._schedule_chat_matching_if_eligible(
        "candidate-1", {"skills": ["Python"]}, {"matching_profile_revision": 1, "raw_data": {"skills": ["Java"]}}
    ) is False

import pytest

from app.chat import service


@pytest.mark.asyncio
async def test_chat_matching_is_not_scheduled_below_profile_threshold(monkeypatch):
    scheduled = []

    async def profile(_candidate_id):
        return {"matching_profile_revision": 3}

    async def strength(_candidate_id, _profile):
        return 89

    async def schedule(*args, **kwargs):
        scheduled.append((args, kwargs))

    monkeypatch.setattr(service, "_get_candidate_row", profile, raising=False)
    monkeypatch.setattr(service, "_effective_profile_strength_percent", strength, raising=False)
    monkeypatch.setattr(service, "_schedule_matching_refresh", schedule, raising=False)

    assert not await service._schedule_chat_matching_if_eligible(
        "candidate-1", {"preferred_locations": ["Pune"]}
    )
    assert scheduled == []


@pytest.mark.asyncio
async def test_chat_matching_schedules_first_crossing_and_relevant_refresh(monkeypatch):
    scheduled = []
    current = {"matching_profile_revision": 8}

    async def profile(_candidate_id):
        return current

    async def strength(_candidate_id, profile_value):
        return 89 if profile_value is before else 90

    async def schedule(*args, **kwargs):
        scheduled.append((args, kwargs))

    before = {"matching_profile_revision": 7}
    monkeypatch.setattr(service, "_get_candidate_row", profile, raising=False)
    monkeypatch.setattr(service, "_effective_profile_strength_percent", strength, raising=False)
    monkeypatch.setattr(service, "_schedule_matching_refresh", schedule, raising=False)

    assert await service._schedule_chat_matching_if_eligible(
        "candidate-1", {"preferred_locations": ["Pune"]}, before
    )
    assert scheduled[0][0][:2] == ("candidate-1", 8)
    assert scheduled[0][1]["immediate"] is True

    scheduled.clear()
    before = {"matching_profile_revision": 7}
    async def already_complete_strength(_candidate_id, _profile):
        return 90

    monkeypatch.setattr(
        service, "_effective_profile_strength_percent", already_complete_strength,
        raising=False,
    )
    assert not await service._schedule_chat_matching_if_eligible(
        "candidate-1", {"name": "Ada"}, before
    )
    assert scheduled == []


@pytest.mark.asyncio
async def test_matching_schedule_failure_does_not_fail_chat_turn(monkeypatch):
    async def profile(_candidate_id):
        return {"matching_profile_revision": 1}

    async def strength(_candidate_id, _profile):
        return 95

    async def schedule(*_args, **_kwargs):
        raise RuntimeError("retry queue unavailable")

    monkeypatch.setattr(service, "_get_candidate_row", profile, raising=False)
    monkeypatch.setattr(service, "_effective_profile_strength_percent", strength, raising=False)
    monkeypatch.setattr(service, "_schedule_matching_refresh", schedule, raising=False)

    assert await service._schedule_chat_matching_if_eligible(
        "candidate-1", {"skills": ["Python"]}, {"matching_profile_revision": 1}
    ) is False

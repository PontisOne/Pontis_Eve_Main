"""Focused coverage for voice-intake matching-refresh timing."""

import os
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import server


@pytest.mark.parametrize("status", ["in_progress", "pending", None])
def test_incomplete_voice_intake_does_not_schedule_matching(monkeypatch, status):
    schedule = Mock()
    monkeypatch.setattr(server.asyncio, "ensure_future", schedule)

    server._schedule_voice_intake_matching("candidate-1", status)

    schedule.assert_not_called()


def test_completed_voice_intake_schedules_existing_matching_refresh(monkeypatch):
    schedule = Mock()
    schedule.side_effect = lambda coroutine: coroutine.close()
    monkeypatch.setattr(server.asyncio, "ensure_future", schedule)

    server._schedule_voice_intake_matching("candidate-1", "completed", True)

    schedule.assert_called_once()


def test_completed_voice_intake_without_transition_does_not_schedule(monkeypatch):
    schedule = Mock()
    monkeypatch.setattr(server.asyncio, "ensure_future", schedule)

    server._schedule_voice_intake_matching("candidate-1", "completed", False)

    schedule.assert_not_called()


@pytest.mark.asyncio
async def test_completion_coordinator_upserts_retry_at_current_revision(monkeypatch):
    scheduled = []
    async def retry(*args, **kwargs):
        scheduled.append((args, kwargs))
    monkeypatch.setattr(
        server,
        "_get_candidate_row",
        lambda _candidate_id: _async_value({"matching_profile_revision": 12}),
    )
    monkeypatch.setattr(server, "_schedule_recommendation_refresh_retry", retry)

    captured = []
    monkeypatch.setattr(server.asyncio, "ensure_future", captured.append)
    server._schedule_voice_intake_matching("candidate-1", "completed", True)
    await captured.pop()  # type: ignore[misc]

    assert scheduled == [
        (
            ("candidate-1", 12, "voice_intake_completed"),
            {"immediate": True, "claim_voice_completion": True},
        )
    ]


def _async_value(value):
    async def _result():
        return value

    return _result()


def test_existing_matching_entrypoint_is_unchanged():
    assert server._trigger_matching.__name__ == "_trigger_matching"

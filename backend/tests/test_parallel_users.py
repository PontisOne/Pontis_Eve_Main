"""Many people at once: nobody's work blocks or starves anyone else's."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import sarvam_client
from app.lifecycle import middleware
from app.resumes import service as resume_service

# ---------------------------------------------------------------------------
# Sarvam: a fair share, live work first
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gate_never_exceeds_its_limit_and_serves_live_work_first() -> None:
    gate = sarvam_client._PriorityGate(1)
    order: list[str] = []
    await gate.acquire(sarvam_client.LIVE)  # someone's call is running

    async def call(name: str, priority: int) -> None:
        await gate.acquire(priority)
        order.append(name)
        assert gate.active == 1
        await asyncio.sleep(0)
        gate.release()

    background = asyncio.create_task(call("background", sarvam_client.BACKGROUND))
    await asyncio.sleep(0)
    live = asyncio.create_task(call("live", sarvam_client.LIVE))
    await asyncio.sleep(0)
    gate.release()
    await asyncio.gather(background, live)
    # The background call queued first, yet the live one got the slot first.
    assert order == ["live", "background"]
    assert gate.active == 0


@pytest.mark.asyncio
async def test_a_cancelled_waiter_gives_its_slot_back() -> None:
    gate = sarvam_client._PriorityGate(1)
    await gate.acquire(sarvam_client.LIVE)
    waiter = asyncio.create_task(gate.acquire(sarvam_client.LIVE))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    gate.release()
    assert gate.active == 0
    await asyncio.wait_for(gate.acquire(sarvam_client.LIVE), timeout=1)


def test_background_priority_is_scoped() -> None:
    assert sarvam_client._priority.get() == sarvam_client.LIVE
    with sarvam_client.background_priority():
        assert sarvam_client._priority.get() == sarvam_client.BACKGROUND
    assert sarvam_client._priority.get() == sarvam_client.LIVE


@pytest.mark.asyncio
async def test_sarvam_calls_hold_a_slot_only_while_the_request_runs(
    monkeypatch,
) -> None:
    seen: list[int] = []

    class _Response:
        status_code = 200
        headers: dict[str, str] = {}
        content = b"{}"

        def json(self) -> dict:
            return {"choices": [{"message": {"content": "hi"}}], "usage": {}}

        def raise_for_status(self) -> None:
            return None

    class _Client:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            return None

        async def post(self, *_args, **_kwargs):
            seen.append(sarvam_client._gate().active)
            return _Response()

    monkeypatch.setattr(sarvam_client.httpx, "AsyncClient", _Client)
    monkeypatch.setattr("llm_telemetry.submit", lambda *_a, **_k: None)
    client = sarvam_client.SarvamClient(api_key="k")
    await client.chat.completions.create(model="m", messages=[])
    assert seen == [1]
    assert sarvam_client._gate().active == 0


# ---------------------------------------------------------------------------
# Resume uploads: each person has their own allowance
# ---------------------------------------------------------------------------


def _request(path: str, *, query: str = "", headers=None, host: str = "10.0.0.1"):
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "query_string": query.encode(),
        "headers": [
            (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
        ],
        "client": (host, 1234),
        "server": ("test", 80),
        "scheme": "http",
    }
    from starlette.requests import Request

    return Request(scope)


def test_upload_allowance_is_per_person_not_per_network() -> None:
    first = _request("/api/onboarding/parse-resume", query="existing_id=a")
    second = _request("/api/onboarding/parse-resume", query="existing_id=b")
    # Same address (one office, or the hosting proxy), different people.
    assert middleware._resume_client_key(first) != middleware._resume_client_key(second)
    signup = _request(
        "/api/onboarding/parse-resume", headers={"X-Google-Registration": "tok123"}
    )
    assert middleware._resume_client_key(signup).startswith("registration:")
    anonymous = _request("/api/onboarding/parse-resume")
    assert middleware._resume_client_key(anonymous) == "address:10.0.0.1"


@pytest.mark.asyncio
async def test_onboarding_upload_never_waits_for_a_processing_slot(
    monkeypatch,
) -> None:
    semaphore = asyncio.Semaphore(1)
    await semaphore.acquire()  # every slot is busy
    monkeypatch.setattr(middleware, "_resume_processing_semaphore", semaphore)
    monkeypatch.setattr(middleware, "_resume_rate_limited", lambda _key: False)

    async def call_next(_request):
        return "accepted"

    request = _request("/api/onboarding/parse-resume", query="existing_id=a")
    result = await asyncio.wait_for(
        middleware.protect_resume_processing(request, call_next), timeout=1
    )
    assert result == "accepted"


# ---------------------------------------------------------------------------
# A resume left behind by a restart never keeps the button disabled
# ---------------------------------------------------------------------------


class _Session:
    def __init__(self, rows: list[tuple[str]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict]] = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args) -> None:
        return None

    async def execute(self, statement, params):
        self.calls.append((str(statement), params))
        return SimpleNamespace(fetchall=lambda: self.rows)

    async def commit(self) -> None:
        self.committed = True


@pytest.mark.asyncio
async def test_stuck_processing_is_marked_failed_but_never_a_running_one() -> None:
    session = _Session([("c-stuck",)])
    recovered = await resume_service.recover_stuck_resume_processing(
        lambda: session, {"c-running"}
    )
    assert recovered == 1
    sql, params = session.calls[0]
    assert "parsing_status = 'pending'" in sql
    # Sign-up rows are pending without ever starting: never touched.
    assert "parsing_started_at IS NOT NULL" in sql
    assert params["active"] == ["c-running"]
    assert params["error"] == resume_service.RESUME_PROCESSING_FAILED_ERROR
    assert session.committed

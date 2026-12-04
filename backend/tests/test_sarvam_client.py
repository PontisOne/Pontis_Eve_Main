import json
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from sarvam_client import (
    SarvamAuthenticationError,
    SarvamClient,
    SarvamMalformedResponseError,
    SarvamProviderError,
    SarvamRateLimitError,
    SarvamTimeoutError,
)


class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "https://api.sarvam.ai/v1/chat/completions")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError("provider error", request=request, response=response)


class FakeAsyncClient:
    def __init__(self, post):
        self.post = post

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def make_client(max_retries=2):
    return SarvamClient(
        api_key="test-sarvam-key",
        base_url="https://api.sarvam.ai",
        max_retries=max_retries,
    )


def patch_http(post):
    return patch(
        "sarvam_client.httpx.AsyncClient",
        side_effect=lambda **_kwargs: FakeAsyncClient(post),
    )


def success_payload():
    return {
        "id": "chatcmpl-test",
        "model": "sarvam-105b",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Namaste"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
    }


@pytest.mark.asyncio
async def test_successful_chat_completion_uses_sarvam_request_contract():
    post = AsyncMock(return_value=FakeResponse(payload=success_payload()))
    telemetry = Mock()

    with patch_http(post), patch("llm_telemetry.submit", telemetry), patch(
        "llm_telemetry.cost_usd", return_value=0.001
    ):
        response = await make_client(max_retries=0).chat.completions.create(
            model="sarvam-105b",
            messages=[{"role": "user", "content": "Hello"}],
            _telemetry={"workflow": "test_workflow", "request_id": "request-1"},
        )

    assert response.model == "sarvam-105b"
    assert response.choices[0].message.content == "Namaste"
    assert response.usage.total_tokens == 16
    post.assert_awaited_once()
    (url,) = post.await_args.args
    kwargs = post.await_args.kwargs
    assert url == "https://api.sarvam.ai/v1/chat/completions"
    assert kwargs["headers"]["api-subscription-key"] == "test-sarvam-key"
    assert kwargs["json"]["model"] == "sarvam-105b"
    assert kwargs["json"]["reasoning_effort"] is None
    assert telemetry.call_count == 1
    event = telemetry.call_args.args[0][0]
    assert event["provider"] == "sarvam"
    assert event["success"] is True
    assert event["total_tokens"] == 16
    assert "test-sarvam-key" not in json.dumps(event, default=str)


@pytest.mark.asyncio
async def test_explicit_reasoning_effort_is_preserved_in_request_payload():
    post = AsyncMock(return_value=FakeResponse(payload=success_payload()))

    with patch_http(post), patch("llm_telemetry.submit", Mock()), patch(
        "llm_telemetry.cost_usd", return_value=0.001
    ):
        await make_client(max_retries=0).chat.completions.create(
            model="sarvam-105b",
            messages=[{"role": "user", "content": "Hello"}],
            reasoning_effort="high",
        )

    assert post.await_args.kwargs["json"]["reasoning_effort"] == "high"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_authentication_errors_do_not_retry(status_code):
    post = AsyncMock(return_value=FakeResponse(status_code=status_code, payload={}))
    sleep = AsyncMock()

    with patch_http(post), patch("sarvam_client.asyncio.sleep", sleep):
        with pytest.raises(SarvamAuthenticationError):
            await make_client(max_retries=3).chat.completions.create(
                model="sarvam-105b", messages=[]
            )

    assert post.await_count == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_rate_limit_retries_then_raises_and_records_failure():
    post = AsyncMock(
        return_value=FakeResponse(status_code=429, payload={}, headers={"retry-after": "0"})
    )
    sleep = AsyncMock()
    telemetry = Mock()

    with patch_http(post), patch("sarvam_client.asyncio.sleep", sleep), patch(
        "llm_telemetry.submit", telemetry
    ):
        with pytest.raises(SarvamRateLimitError):
            await make_client(max_retries=2).chat.completions.create(
                model="sarvam-105b", messages=[]
            )

    assert post.await_count == 3
    assert sleep.await_count == 2
    assert all(call.args[0] >= 0.1 for call in sleep.await_args_list)
    assert all(call.args[0][0]["error_type"] == "rate_limit" for call in telemetry.call_args_list)


@pytest.mark.asyncio
async def test_server_error_retries_then_raises_provider_error():
    post = AsyncMock(return_value=FakeResponse(status_code=500, payload={}))
    sleep = AsyncMock()

    with patch_http(post), patch("sarvam_client.asyncio.sleep", sleep):
        with pytest.raises(SarvamProviderError):
            await make_client(max_retries=2).chat.completions.create(
                model="sarvam-105b", messages=[]
            )

    assert post.await_count == 3
    assert sleep.await_count == 2


@pytest.mark.asyncio
async def test_timeout_retries_then_raises_timeout_error():
    post = AsyncMock(side_effect=httpx.TimeoutException("timed out"))
    sleep = AsyncMock()
    telemetry = Mock()

    with patch_http(post), patch("sarvam_client.asyncio.sleep", sleep), patch(
        "llm_telemetry.submit", telemetry
    ):
        with pytest.raises(SarvamTimeoutError):
            await make_client(max_retries=2).chat.completions.create(
                model="sarvam-105b", messages=[]
            )

    assert post.await_count == 3
    assert sleep.await_count == 2
    assert all(call.args[0][0]["error_type"] == "timeout" for call in telemetry.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(payload=ValueError("invalid JSON")),
        FakeResponse(payload={}),
        FakeResponse(payload={"choices": [{"index": 0}]}),
    ],
    ids=["invalid-json", "missing-choices", "missing-message"],
)
async def test_malformed_responses_raise_sarvam_error(response):
    post = AsyncMock(return_value=response)

    with patch_http(post):
        with pytest.raises(SarvamMalformedResponseError):
            await make_client(max_retries=2).chat.completions.create(
                model="sarvam-105b", messages=[]
            )

    assert post.await_count == 1


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=False,
    reason="SarvamClient does not currently guard success telemetry submission",
)
async def test_telemetry_failure_does_not_break_successful_request():
    post = AsyncMock(return_value=FakeResponse(payload=success_payload()))

    with patch_http(post), patch(
        "llm_telemetry.submit", Mock(side_effect=RuntimeError("telemetry unavailable"))
    ), patch("llm_telemetry.cost_usd", return_value=0.001):
        response = await make_client(max_retries=0).chat.completions.create(
            model="sarvam-105b", messages=[]
        )

    assert response.choices[0].message.content == "Namaste"


@pytest.mark.asyncio
async def test_telemetry_failure_does_not_replace_provider_failure():
    post = AsyncMock(return_value=FakeResponse(status_code=429, payload={}))
    sleep = AsyncMock()

    with patch_http(post), patch("sarvam_client.asyncio.sleep", sleep), patch(
        "llm_telemetry.submit", Mock(side_effect=RuntimeError("telemetry unavailable"))
    ):
        with pytest.raises(SarvamRateLimitError):
            await make_client(max_retries=0).chat.completions.create(
                model="sarvam-105b", messages=[]
            )

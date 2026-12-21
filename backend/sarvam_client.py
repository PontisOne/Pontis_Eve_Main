"""Async Sarvam chat-completions client used by Eve's LLM workflows."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from types import SimpleNamespace
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class SarvamError(RuntimeError):
    """Base error for Sarvam requests."""


class SarvamAuthenticationError(SarvamError):
    """Sarvam rejected the configured credential."""


class SarvamRateLimitError(SarvamError):
    """Sarvam rate-limited the request after retries were exhausted."""


class SarvamTimeoutError(SarvamError):
    """Sarvam did not respond before the configured timeout."""


class SarvamProviderError(SarvamError):
    """Sarvam returned an unavailable or otherwise unsuccessful response."""


class SarvamMalformedResponseError(SarvamError):
    """Sarvam returned a response that did not match the chat contract."""


class AllKeysRateLimitedError(SarvamError):
    """Compatibility error for callers that handle exhausted provider retries."""


def _namespace(value: Any) -> Any:
    if isinstance(value, dict):
        return SimpleNamespace(**{key: _namespace(item) for key, item in value.items()})
    if isinstance(value, list):
        return [_namespace(item) for item in value]
    return value


class _Completions:
    def __init__(self, client: "SarvamClient") -> None:
        self._client = client

    async def create(self, **kwargs: Any) -> Any:
        return await self._client.chat_completions_create(**kwargs)


class _Chat:
    def __init__(self, client: "SarvamClient") -> None:
        self.completions = _Completions(client)


class SarvamClient:
    """Small OpenAI-shaped adapter for Sarvam's chat completions endpoint."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout_seconds: float | None = None,
        max_retries: int | None = None,
    ) -> None:
        self.api_key = (api_key or os.environ.get("SARVAM_API_KEY", "")).strip()
        self.base_url = (base_url or os.environ.get("SARVAM_BASE_URL", "https://api.sarvam.ai")).rstrip("/")
        version = os.environ.get("SARVAM_API_VERSION", "v1").strip("/")
        self.endpoint = f"{self.base_url}/{version}/chat/completions"
        self.timeout = timeout_seconds or float(os.environ.get("SARVAM_TIMEOUT_SECONDS", "60"))
        self.max_retries = max_retries if max_retries is not None else int(os.environ.get("SARVAM_MAX_RETRIES", "2"))
        self.chat = _Chat(self)

    async def chat_completions_create(self, **kwargs: Any) -> Any:
        from llm_telemetry import cost_usd, submit

        metadata = dict(kwargs.pop("_telemetry", {}) or {})
        model = kwargs.get("model") or os.environ.get("SARVAM_MODEL", "sarvam-105b")
        kwargs.setdefault("reasoning_effort", None)
        request_id = metadata.get("request_id") or str(uuid.uuid4())
        started = time.monotonic()
        last_error: Exception | None = None

        if not self.api_key:
            try:
                submit(
                    [
                        {
                            "provider": "sarvam",
                            "model": model,
                            "workflow": metadata.get("workflow", "chat_generation"),
                            "function_name": metadata.get("function_name", "chat_completions_create"),
                            "endpoint": metadata.get("endpoint"),
                            "request_id": request_id,
                            "status": None,
                            "success": False,
                            "error_type": "authentication",
                            "is_fallback": False,
                        }
                    ]
                )
            except Exception:
                logger.warning("Unable to record Sarvam failure telemetry", exc_info=True)
            raise SarvamAuthenticationError("Sarvam authentication failed.")

        def telemetry_event(**fields: Any) -> dict[str, Any]:
            return {
                "created_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc),
                "provider": "sarvam",
                "model": model,
                "workflow": metadata.get("workflow", "chat_generation"),
                "function_name": metadata.get("function_name", "chat_completions_create"),
                "candidate_id": metadata.get("candidate_id"),
                "user_id": metadata.get("user_id"),
                "job_id": metadata.get("job_id"),
                "endpoint": metadata.get("endpoint"),
                "request_id": request_id,
                "attempt": attempt + 1,
                "key_id": None,
                "latency_ms": (time.monotonic() - started) * 1000,
                "total_attempts": attempt + 1,
                "is_retry": attempt > 0,
                "previous_attempt_failed": attempt > 0,
                "session_id": metadata.get("session_id"),
                "vapi_call_id": metadata.get("vapi_call_id"),
                "is_fallback": False,
                **fields,
            }

        def record_failure(**fields: Any) -> None:
            try:
                submit([telemetry_event(success=False, input_tokens=None, output_tokens=None, total_tokens=None, cost_usd=None, provider_request_id=None, **fields)])
            except Exception:
                logger.warning("Unable to record Sarvam failure telemetry", exc_info=True)

        for attempt in range(self.max_retries + 1):
            response = None
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.post(
                        self.endpoint,
                        headers={"api-subscription-key": self.api_key, "Content-Type": "application/json"},
                        json={**kwargs, "model": model},
                    )
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < self.max_retries:
                        try:
                            retry_after = float(response.headers.get("retry-after", "1"))
                        except (TypeError, ValueError):
                            retry_after = 1.0
                        await asyncio.sleep(max(0.1, min(retry_after, 30.0)))
                        continue
                if response.status_code in (401, 403):
                    raise SarvamAuthenticationError("Sarvam authentication failed.")
                if response.status_code == 429:
                    raise SarvamRateLimitError("Sarvam rate limit exceeded after retries.")
                if response.status_code >= 400:
                    raise SarvamProviderError("Sarvam provider rejected the request.")
                response.raise_for_status()
                response_body = getattr(response, "content", None)
                if response_body is None:
                    response_body = getattr(response, "text", "")
                response_size = len(response_body or b"")
                logger.info(
                    "[sarvam] response status=%d duration_ms=%d response_bytes=%d",
                    response.status_code,
                    int((time.monotonic() - started) * 1000),
                    response_size,
                )
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise SarvamMalformedResponseError("Sarvam returned invalid JSON.") from exc
                choices = payload.get("choices") if isinstance(payload, dict) else None
                if not choices or not isinstance(choices, list) or not choices[0].get("message"):
                    raise SarvamMalformedResponseError("Sarvam returned an empty or malformed completion.")
                usage = payload.get("usage") or {}
                event = telemetry_event(
                    status=response.status_code,
                    success=True,
                    input_tokens=usage.get("prompt_tokens"),
                    output_tokens=usage.get("completion_tokens"),
                    total_tokens=usage.get("total_tokens"),
                    cost_usd=cost_usd(usage.get("prompt_tokens"), usage.get("completion_tokens")),
                    error_type=None,
                    provider_request_id=payload.get("id"),
                )
                submit([event])
                return _namespace(payload)
            except httpx.TimeoutException as exc:
                last_error = SarvamTimeoutError("Sarvam request timed out.")
                logger.warning(
                    "[sarvam] timeout attempt=%d duration_ms=%d",
                    attempt + 1,
                    int((time.monotonic() - started) * 1000),
                )
                record_failure(status=None, error_type="timeout")
                if attempt >= self.max_retries:
                    break
                await asyncio.sleep(min(2**attempt, 8))
            except (httpx.HTTPError, SarvamError) as exc:
                last_error = exc
                if isinstance(exc, SarvamAuthenticationError):
                    record_failure(status=getattr(response, "status_code", None), error_type="authentication")
                elif isinstance(exc, SarvamRateLimitError):
                    record_failure(status=429, error_type="rate_limit")
                elif isinstance(exc, SarvamMalformedResponseError):
                    record_failure(status=getattr(response, "status_code", None), error_type="malformed_response")
                else:
                    record_failure(status=getattr(response, "status_code", None), error_type="provider_error")
                if isinstance(
                    exc,
                    (
                        SarvamAuthenticationError,
                        SarvamMalformedResponseError,
                    ),
                ) or attempt >= self.max_retries:
                    break
                await asyncio.sleep(min(2**attempt, 8))
        if isinstance(last_error, SarvamError):
            raise last_error
        raise SarvamProviderError(
            f"Sarvam request failed after {self.max_retries + 1} attempt(s)."
        ) from last_error

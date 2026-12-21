"""Resume parsing survives noisy or cut-off Sarvam replies and unreadable files.

Production incident: Sarvam returned a reply that was not plain JSON for one
candidate's resume, the parser raised JSONDecodeError on the first try and the
candidate saw "Eve is currently unavailable" with no way forward.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.resumes.service import (
    RESUME_PARSE_INPUT_CHARS,
    RESUME_PARSE_MAX_TOKENS,
    RESUME_UNREADABLE_ERROR,
    extract_resume_text,
    parse_resume_with_llm,
    run_resume_parse_in_background,
)
from fastapi import HTTPException

CANDIDATE_ID = "11111111-2222-3333-4444-555555555555"


def _completion(content: str, finish_reason: str = "stop"):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content), finish_reason=finish_reason
            )
        ]
    )


def _client(create):
    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resume_length",
    [12001, RESUME_PARSE_INPUT_CHARS - 1, RESUME_PARSE_INPUT_CHARS + 1],
)
async def test_sarvam_receives_long_resume_up_to_input_limit(resume_length, caplog):
    caplog.set_level(logging.INFO)
    captured = {}
    create = AsyncMock(return_value=_completion('{"name": "Jane Doe"}'))
    create.side_effect = lambda **kwargs: (captured.update(kwargs) or _completion('{"name": "Jane Doe"}'))
    dependencies = SimpleNamespace(
        sarvam_model="sarvam-test-model",
        openai_client=_client(create),
        sanitize_profile_mapping=lambda value: value,
        bad_request_error=type("BadRequestError", (Exception,), {}),
        openai_rate_limit_error=type("RateLimitError", (Exception,), {}),
        all_keys_rate_limited_error=type("AllKeysRateLimitedError", (Exception,), {}),
        sarvam_authentication_error=type("SarvamAuthenticationError", (Exception,), {}),
        sarvam_error=type("SarvamError", (Exception,), {}),
        sarvam_rate_limit_error=type("SarvamRateLimitError", (Exception,), {}),
        sarvam_timeout_error=type("SarvamTimeoutError", (Exception,), {}),
        log_provider_exception=lambda *_args: None,
    )
    resume_text = "x" * resume_length

    await parse_resume_with_llm(resume_text, dependencies=dependencies)

    sent_text = captured["messages"][1]["content"]
    limit = RESUME_PARSE_INPUT_CHARS
    assert limit == 100_000
    assert sent_text == resume_text[:limit]
    assert (len(sent_text) < len(resume_text)) is (resume_length > limit)
    expected_flag = "truncated=True" if resume_length > limit else "truncated=False"
    assert expected_flag in caplog.text


@pytest.mark.asyncio
async def test_reply_wrapped_in_reasoning_and_fence_is_parsed(monkeypatch):
    import server

    reply = (
        "<think>reading the resume</think>\n```json\n"
        '{"name": "Jane Doe", "skills": ["Python"]}\n```'
    )
    create = AsyncMock(return_value=_completion(reply))
    monkeypatch.setattr(server, "openai_client", _client(create))

    parsed = await server._parse_resume_with_llm("Jane Doe\nPython developer")

    assert parsed["name"] == "Jane Doe"
    assert parsed["skills"] == ["Python"]
    create.assert_awaited_once()
    assert create.await_args.kwargs["max_tokens"] == RESUME_PARSE_MAX_TOKENS[0]
    assert create.await_args.kwargs["response_format"] == {"type": "json_object"}


@pytest.mark.asyncio
async def test_cut_off_reply_is_retried_once_with_a_bigger_budget(monkeypatch):
    import server

    create = AsyncMock(
        side_effect=[
            _completion(
                '{"name": "Jane Doe", "skills": ["Pyth', finish_reason="length"
            ),
            _completion('{"name": "Jane Doe", "skills": ["Python"]}'),
        ]
    )
    monkeypatch.setattr(server, "openai_client", _client(create))

    parsed = await server._parse_resume_with_llm("Jane Doe\nPython developer")

    assert parsed["name"] == "Jane Doe"
    assert create.await_count == 2
    budgets = [call.kwargs["max_tokens"] for call in create.await_args_list]
    assert budgets == list(RESUME_PARSE_MAX_TOKENS)
    assert budgets[1] > budgets[0]


@pytest.mark.asyncio
async def test_two_unreadable_replies_still_fail_with_502(monkeypatch):
    import server

    create = AsyncMock(return_value=_completion("not json at all"))
    monkeypatch.setattr(server, "openai_client", _client(create))

    with pytest.raises(HTTPException) as raised:
        await server._parse_resume_with_llm("Jane Doe\nPython developer")

    assert raised.value.status_code == 502
    assert "invalid response" in raised.value.detail
    assert create.await_count == len(RESUME_PARSE_MAX_TOKENS)


@pytest.mark.asyncio
async def test_reply_without_choices_is_retried(monkeypatch):
    import server

    create = AsyncMock(
        side_effect=[
            SimpleNamespace(choices=[]),
            _completion('{"name": "Jane Doe"}'),
        ]
    )
    monkeypatch.setattr(server, "openai_client", _client(create))

    parsed = await server._parse_resume_with_llm("Jane Doe\nPython developer")

    assert parsed["name"] == "Jane Doe"
    assert create.await_count == 2


def test_unreadable_word_file_returns_empty_text_instead_of_crashing():
    def broken_reader(_bytes, _extension):
        raise RuntimeError("corrupt document")

    text, used_ocr = extract_resume_text(
        b"not a docx", ".docx", word_extractor=broken_reader
    )

    assert text == ""
    assert used_ocr is False


class _FakeDb:
    def __init__(self, store: dict):
        self.store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, statement, params=None):
        sql = str(statement)
        params = params or {}
        if "parsing_status = 'failed'" in sql:
            self.store["parsing_status"] = "failed"
            self.store["last_error"] = params["error"]
        return MagicMock()

    async def commit(self):
        self.store["commits"] = self.store.get("commits", 0) + 1


async def _run_background(store: dict, *, resume_text: str, parse: AsyncMock):
    upsert = AsyncMock()
    deps = SimpleNamespace(
        session_local=lambda: _FakeDb(store),
        extract_resume_text=lambda _bytes, _ext: (resume_text, False),
        upsert_candidate=upsert,
        run_profile_ai=None,
        trigger_matching=AsyncMock(),
        seed_employment_gaps=None,
    )
    active: set[str] = set()
    await run_resume_parse_in_background(
        CANDIDATE_ID,
        b"%PDF-1.4 fake",
        "resume.pdf",
        dependencies=deps,
        active_candidates=active,
        parse_resume=parse,
    )
    return upsert, active


@pytest.mark.asyncio
async def test_resume_without_text_is_marked_unreadable_without_calling_sarvam():
    store: dict = {}
    parse = AsyncMock()

    upsert, active = await _run_background(store, resume_text="   ", parse=parse)

    assert store["parsing_status"] == "failed"
    assert store["last_error"] == RESUME_UNREADABLE_ERROR
    assert "read any text" in store["last_error"]
    parse.assert_not_awaited()
    upsert.assert_not_awaited()
    assert CANDIDATE_ID not in active


@pytest.mark.asyncio
async def test_provider_failure_keeps_the_generic_processing_error():
    store: dict = {}
    parse = AsyncMock(
        side_effect=HTTPException(status_code=502, detail="invalid response")
    )

    upsert, _ = await _run_background(
        store, resume_text="resume text " * 20, parse=parse
    )

    assert store["parsing_status"] == "failed"
    assert store["last_error"] == (
        "We couldn't process that resume. Please check the file and try again."
    )
    upsert.assert_not_awaited()

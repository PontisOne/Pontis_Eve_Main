from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from job_search_schemas import JobSearchContext, JobSearchFilters
from job_search_service import resolve_filters


def test_explicit_filters_override_context_and_saved_preferences():
    filters, context = resolve_filters(
        JobSearchFilters(location="Pune"),
        JobSearchContext(role="Java Backend Developer", employment_type="Full-time"),
        {
            "role": "Python Developer",
            "location": "Bengaluru",
            "employment_type": "Contract",
        },
    )
    assert filters.role == "Java Backend Developer"
    assert filters.location == "Pune"
    assert filters.employment_type == "Full-time"
    assert context.location == "Pune"


def test_saved_preferences_are_defaults_when_context_is_empty():
    filters, _ = resolve_filters(
        JobSearchFilters(),
        None,
        {
            "role": "Backend Developer",
            "location": "Hyderabad",
            "employment_type": "Full-time",
            "skills": ["Python"],
        },
    )
    assert filters.role == "Backend Developer"
    assert filters.location == "Hyderabad"
    assert filters.employment_type == "Full-time"
    assert filters.skills == ["Python"]


def test_search_only_classification_blocks_profile_mutation_without_tool_calls():
    import server

    assert server._is_search_only_chat_turn("Show me Java jobs in Pune") is True
    assert (
        server._is_search_only_chat_turn("I have five years of Python experience")
        is False
    )
    assert (
        server._is_search_only_chat_turn("Show me jobs and update my profile") is False
    )


@pytest.mark.asyncio
async def test_saved_preference_categories_use_or_semantics_and_sql_experience_filter():
    from job_search_service import search_jobs

    captured = {}

    class Result:
        def mappings(self):
            return self

        def all(self):
            return []

        def fetchone(self):
            return {
                "preferred_roles": ["Backend Developer", "Platform Engineer"],
                "preferred_locations": ["Hyderabad", "Pune", "Bangalore"],
                "employment_types": ["Full-time", "Contract"],
                "remote_preference": "",
            }

    class Session:
        async def execute(self, statement, params=None):
            captured["sql"] = str(statement)
            captured["params"] = params or {}
            if "candidate_preferences" in str(statement):
                return Result()
            return Result()

    await search_jobs(
        Session(),
        "candidate-1",
        JobSearchFilters(experience_min=3, experience_max=7),
        None,
    )
    assert captured["sql"].count("role_") >= 2
    assert captured["sql"].count("location_") >= 3
    assert captured["sql"].count("employment_type_") >= 2
    assert "regexp_match" in captured["sql"]


@pytest.mark.asyncio
async def test_tool_loop_executes_registered_tools_and_returns_final_response(
    monkeypatch,
):
    import server

    calls = []

    async def completion(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    id="call-1",
                                    function=SimpleNamespace(
                                        name="search_jobs",
                                        arguments=json.dumps({"location": "Pune"}),
                                    ),
                                )
                            ],
                        )
                    )
                ]
            )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content='{"reply":"Found jobs","intent":"job_search","profile_updates":{},"extracted_fields":{},"confidence":1,"needs_clarification":false,"next_question":null}'
                    )
                )
            ]
        )

    async def execute(name, arguments, candidate_id, context):
        assert name == "search_jobs"
        assert candidate_id == "candidate-1"
        return {"jobs": []}, {"location": "Pune"}

    monkeypatch.setattr(
        server,
        "openai_client",
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=completion))
        ),
    )
    monkeypatch.setattr(server, "_execute_chat_search_tool", execute)
    response, messages = await server._chat_completion_with_search_tools(
        messages=[
            {"role": "system", "content": "test"},
            {"role": "user", "content": "jobs"},
        ],
        candidate_id="candidate-1",
        session_id="session-1",
    )
    assert response.choices[0].message.content.startswith("{")
    assert any(message.get("role") == "_eve_search_context" for message in messages)
    assert len(calls) == 2

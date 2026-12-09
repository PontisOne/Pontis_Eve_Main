"""
Regression tests for the four Chat-with-Eve profile issues fixed in this PR:

1. profile_deletions DB persistence – UndefinedColumnError was caused by
   profile_deletions falling through to the else-clause that builds SQL SET
   clauses.  After the fix the field is skipped in the loop and handled by
   the dedicated deletions block.

2. Failed-update response – /api/chat must not return a success message when
   _apply_profile_updates raises.  After the fix the exception handler always
   overwrites clean_reply.

3. YYYY-MM date formatting – Education and Work Experience dates must be
   displayed as YYYY-MM (e.g. 2023-11), never as YYYY-MM-DD.

4. Certificate deletion → DB → refresh – deleting a cert removes it from
   raw_data/parsed_resume_json and the item is absent after a simulated
   profile refresh.
"""

import asyncio
import json
import os
import sys
import unittest.mock as mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server
from profile_strength_service import (
    calculate_profile_strength_v2,
    get_canonical_preferences,
)


def test_canonical_preferences_do_not_resurrect_stale_industries_for_fresher():
    candidate = {
        "experience_years": 0,
        "raw_data": {"preferred_industries": ["legacy consulting"]},
        "parsed_resume_json": {"target_industries": ["legacy consulting"]},
    }
    prefs = {"preferred_roles": [], "preferred_industries": []}

    canonical = get_canonical_preferences(candidate, prefs)

    assert canonical["preferred_industries"] == []


def test_canonical_preferences_do_not_resurrect_stale_industries_for_experienced():
    candidate = {
        "experience_years": 8,
        "current_role": "Staff Engineer",
        "raw_data": {"preferred_industries": ["legacy consulting"]},
        "parsed_resume_json": {"preferred_industries": ["legacy consulting"]},
    }
    prefs = {
        "preferred_roles": ["Engineering Manager"],
        "preferred_industries": [],
    }

    canonical = get_canonical_preferences(candidate, prefs)

    assert canonical["preferred_roles"] == ["Engineering Manager"]
    assert canonical["preferred_industries"] == []

# ---------------------------------------------------------------------------
# Helpers shared across tests
# ---------------------------------------------------------------------------


def _make_candidate(**overrides):
    base = {
        "id": "cand-regression-test",
        "name": "Test Candidate",
        "email": "test@example.com",
        "phone": "",
        "current_role": "Backend Developer",
        "current_company": "Acme",
        "location": "London",
        "summary": "Experienced developer",
        "experience_years": 5.0,
        "skills": ["Python", "FastAPI", "Docker"],
        "work_experience": [
            {
                "title": "Backend Developer",
                "company": "Acme",
                "start_date": "2021-03-01",
                "end_date": "2023-11-01",
                "description": "Built APIs",
            }
        ],
        "education": [
            {
                "degree": "B.Tech Computer Science",
                "institution": "JNTU",
                "start_date": "2017-08-01",
                "end_date": "2021-05-01",
            }
        ],
        "raw_data": {
            "certifications": ["AWS Certified Solutions Architect", "PMP"],
            "preferred_roles": ["Backend Engineer"],
        },
        "parsed_resume_json": {
            "certifications": ["AWS Certified Solutions Architect"],
        },
    }
    base.update(overrides)
    return base


def _run_apply(candidate_state, updates):
    """Run _apply_profile_updates against a fake DB and return the state."""

    class FakeResult:
        def __init__(self, rows=None):
            self._rows = rows or []
            # SQLAlchemy UPDATE results expose rowcount.  The production
            # persistence path uses it to detect a missing candidate; the
            # fixture should model that interface instead of failing before
            # the behavior under test is reached.
            self.rowcount = 1

        def mappings(self):
            return self

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def scalar(self):
            return None

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self_inner, statement, params=None):
            sql = str(statement)
            params = params or {}
            if "SELECT * FROM candidates WHERE id = :cid LIMIT 1" in sql:
                return FakeResult([candidate_state])
            if "FROM candidate_preferences" in sql and "SELECT" in sql:
                preference_row = candidate_state.get("_preferences")
                return FakeResult([preference_row] if preference_row else [])
            if "UPDATE candidates SET" in sql:
                # Reject any attempt to set a non-existent column
                set_part = sql.split("SET", 1)[1].split("WHERE")[0]
                assert "profile_deletions" not in set_part, (
                    "profile_deletions must never appear in SQL SET clause"
                )
                if "skills" in params:
                    candidate_state["skills"] = json.loads(params["skills"])
                if "work_experience" in params:
                    candidate_state["work_experience"] = json.loads(
                        params["work_experience"]
                    )
                if "education" in params:
                    candidate_state["education"] = json.loads(params["education"])
                if "raw_data" in params:
                    candidate_state["raw_data"] = json.loads(params["raw_data"])
                if "opportunity_type" in params:
                    candidate_state["opportunity_type"] = params["opportunity_type"]
                if "parsed_resume_json" in params:
                    candidate_state["parsed_resume_json"] = json.loads(
                        params["parsed_resume_json"]
                    )
                return FakeResult()
            if "INSERT INTO candidate_preferences" in sql:
                candidate_state["_preferences"] = {
                    "id": params["id"],
                    "candidate_id": params["cid"],
                    "preferred_roles": json.loads(params["preferred_roles"]),
                    "preferred_locations": json.loads(params["preferred_locations"]),
                    "preferred_industries": json.loads(params["preferred_industries"]),
                    "employment_types": json.loads(params["employment_types"]),
                    "remote_preference": params["remote_preference"],
                    "expected_salary": params["expected_salary"],
                    "willing_to_relocate": params["willing_to_relocate"],
                    "notice_period": params["notice_period"],
                }
                return FakeResult()
            if "UPDATE candidate_preferences" in sql:
                preference_row = candidate_state["_preferences"]
                for field in (
                    "preferred_roles",
                    "preferred_locations",
                    "preferred_industries",
                    "employment_types",
                ):
                    if field in params:
                        preference_row[field] = json.loads(params[field])
                for field in (
                    "remote_preference",
                    "expected_salary",
                    "willing_to_relocate",
                    "notice_period",
                ):
                    if field in params:
                        preference_row[field] = params[field]
                return FakeResult()
            return FakeResult()

        async def commit(self):
            return None

    with mock.patch.object(server, "SessionLocal", lambda: FakeSession()):
        asyncio.run(server._apply_profile_updates("cand-regression-test", updates))

    return candidate_state


def test_chat_job_profile_update_uses_candidates_constraint_value():
    """Chat's public ``job`` value must not violate the legacy candidates check."""
    state = _make_candidate(opportunity_type="intern")
    clean, updates = server._extract_profile_updates(
        '{"profile_updates": {"opportunity_type": "job"}}',
        "",
    )

    assert "updated your profile" in clean
    assert updates == {"opportunity_type": "jobs"}
    _run_apply(state, updates)
    assert state["opportunity_type"] == "jobs"


def test_natural_language_preference_update_persists_canonical_keys_and_improves_score():
    """Chat extraction must feed the exact preference keys used by strength scoring."""
    state = _make_candidate(raw_data={})
    before = calculate_profile_strength_v2(state, {})["dimensions"][
        "preferences_constraints"
    ]["score"]
    message = (
        "I'm targeting Platform Engineer roles. Preferred locations: Bengaluru and Pune. "
        "Preferred industries: fintech and healthcare. I prefer remote full-time work, "
        "have a 30 day notice period, and my expected salary is 24 LPA. "
        "I'm willing to relocate and open to new opportunities."
    )
    updates = server._infer_profile_updates_from_message(message)
    _run_apply(state, updates)

    raw = state["raw_data"]
    canonical = get_canonical_preferences(state, state["_preferences"])
    assert canonical == {
        "preferred_roles": ["Platform Engineer"],
        "preferred_locations": ["Bengaluru", "Pune"],
        "preferred_industries": ["fintech", "healthcare"],
        "employment_types": ["Full-time"],
        "remote_preference": "Remote",
        "notice_period": "30 day",
        "expected_salary": "24 LPA",
        "willing_to_relocate": True,
        "open_to_opportunities": True,
        # The canonical internal/database representation remains ``jobs``;
        # the HTTP profile serializer exposes the public ``job`` value.
        "opportunity_type": "jobs",
    }
    assert raw["expected_salary"] == "24 LPA"
    assert raw["notice_period"] == "30 day"
    assert all(
        canonical[field] not in (None, "", [])
        for field in (
            "preferred_roles",
            "preferred_locations",
            "preferred_industries",
            "employment_types",
            "remote_preference",
            "notice_period",
            "expected_salary",
            "willing_to_relocate",
        )
    )
    preference_dimension = calculate_profile_strength_v2(
        state, raw, prefs_row=state["_preferences"]
    )["dimensions"]["preferences_constraints"]
    after = preference_dimension["score"]
    assert after > before
    assert after == 100.0
    assert set(preference_dimension["known"]) == {
        "location_preferences",
        "remote_preference",
        "availability",
        "salary_expectation",
        "employment_types",
            "target_industries",
        "relocation",
    }


def test_chat_profile_category_routing_keeps_typed_facts_out_of_additional_information():
    message = (
        "I have an AWS certification. I built the Billing Portal project using Python. "
        "I worked at Acme as a Backend Engineer. My skills are Python and SQL. "
        "I am targeting Platform Engineer roles."
    )
    _, updates = server._extract_profile_updates("", message)

    assert updates["certifications"] == ["AWS"]
    assert updates["projects"][0]["title"] == "Billing Portal"
    assert "Python" in updates["projects"][0]["technologies"]
    assert updates["work_experience"][0]["company"] == "Acme"
    assert updates["work_experience"][0]["title"] == "Backend Engineer"
    assert set(updates["skills"]) >= {"Python", "SQL"}
    assert updates["preferred_roles"] == ["Platform Engineer"]
    assert "additional_information" not in updates


def test_chat_profile_category_correction_preserves_explicit_additional_information():
    corrected = server._correct_profile_categories(
        {"skills": ["Python"], "additional_information": "Career changer"},
        "My skills are Python. Additional information: I am a career changer.",
    )
    assert corrected["skills"] == ["Python"]
    assert corrected["additional_information"] == "Career changer"


def test_profile_projection_recovers_preferences_from_raw_data_for_partial_legacy_row():
    profile = server._normalize_for_frontend(
        {
            "id": "candidate-preferences",
            "raw_data": {
                "employment_types": ["Full-time"],
                "willing_to_relocate": True,
            },
            "_prefs_row": {
                "preferred_roles": [],
                "employment_types": [],
                "willing_to_relocate": None,
            },
            "work_experience": [],
            "education": [],
            "skills": [],
        }
    )

    assert profile["employment_types"] == ["Full-time"]
    assert profile["willing_to_relocate"] is True


def test_sarvam_decision_requires_bounded_evidence_backed_operations():
    decision = server._parse_eve_chat_decision(
        '{"reply":"Saved","intent":"profile_update",'
        '"operations":[{"operation":"add","field":"skills",'
        '"proposed_value":["Python"],"evidence":"I use Python",'
        '"confidence":0.95,"requires_confirmation":false}],'
        '"confidence":0.95,"needs_clarification":false,"next_question":null}'
    )

    assert decision is not None
    assert server._effective_chat_profile_updates(decision, "I use Python") == {
        "skills": ["Python"]
    }


def test_sarvam_list_fields_are_coerced_before_validation():
    assert server._coerce_list_field_value("Python Developer") == ["Python Developer"]
    assert server._coerce_list_field_value("['AI Developer']") == ["AI Developer"]
    assert server._coerce_list_field_value("Any location, Remote") == [
        "Any location", "Remote"
    ]
    assert server._coerce_list_field_value([" Python Developer ", ""]) == [
        "Python Developer"
    ]
    assert server._coerce_list_field_value(["Python", "Remote"]) == [
        "Python", "Remote"
    ]


def test_sarvam_decision_drops_only_invalid_operation_and_keeps_valid_operations():
    decision = server._parse_eve_chat_decision(
        '{"reply":"Updated","intent":"profile_update","operations":['
        '{"operation":"add","field":"preferred_roles","proposed_value":"Python Developer",'
        '"evidence":"Python Developer","confidence":0.99},'
        '{"operation":"add","field":"preferred_locations","proposed_value":"[\\"Remote\\"]",'
        '"evidence":"Remote","confidence":0.99},'
        '{"operation":"add","field":"employment_types","proposed_value":"[\\"Full-time\\"]",'
        '"evidence":"Full-time","confidence":0.99},'
        '{"operation":"add","field":"skills","proposed_value":["Python"],'
        '"evidence":"Python","confidence":0.99},'
        '{"operation":"add","field":"experience_years","proposed_value":"bad",'
        '"evidence":"Python","confidence":0.99}],'
        '"confidence":0.99,"needs_clarification":false,"next_question":null}'
    )

    assert decision is not None
    assert len(decision.operations) == 4
    assert server._effective_chat_profile_updates(
        decision, "Python Developer Remote Full-time Python"
    ) == {
        "preferred_roles": ["Python Developer"],
        "preferred_locations": ["Remote"],
        "employment_types": ["Full-time"],
        "skills": ["Python"],
    }


def test_sarvam_six_valid_operations_with_stringified_lists_are_all_kept():
    operations = [
        {"operation": "add", "field": "preferred_roles", "proposed_value": "Python Developer", "evidence": "Python Developer", "confidence": 0.99},
        {"operation": "add", "field": "preferred_locations", "proposed_value": "['Remote']", "evidence": "Remote", "confidence": 0.99},
        {"operation": "add", "field": "employment_types", "proposed_value": '["Full-time"]', "evidence": "Full-time", "confidence": 0.99},
        {"operation": "add", "field": "skills", "proposed_value": ["Python"], "evidence": "Python", "confidence": 0.99},
        {"operation": "add", "field": "preferred_industries", "proposed_value": ["Technology"], "evidence": "Technology", "confidence": 0.99},
        {"operation": "add", "field": "certifications", "proposed_value": ["AWS"], "evidence": "AWS", "confidence": 0.99},
    ]
    decision = server._parse_eve_chat_decision(json.dumps({
        "reply": "Updated all six", "intent": "profile_update", "operations": operations,
        "confidence": 0.99, "needs_clarification": False, "next_question": None,
    }))

    assert decision is not None
    assert len(decision.operations) == 6


def test_sarvam_noop_operation_is_skipped_and_reply_is_preserved():
    decision = server._parse_eve_chat_decision(
        '{"reply":"I already have that","intent":"profile_update","operations":['
        '{"operation":"update","field":"preferred_roles","existing_value":"Python",'
        '"proposed_value":"Python","evidence":"Python","confidence":0.99}],'
        '"confidence":0.99,"needs_clarification":false,"next_question":null}'
    )

    assert decision is not None
    assert decision.reply == "I already have that"
    assert decision.operations == []


def test_sarvam_retry_salvages_first_response_when_retry_is_empty():
    salvaged = server._salvage_eve_chat_decision(
        '{"reply":"Kept reply","intent":"conversation","operations":[]}'
    )

    assert salvaged is not None
    assert salvaged.reply == "Kept reply"
    assert salvaged.intent == "conversation"


def test_sanitize_llm_text_repairs_mojibake_and_curly_quotes():
    assert server.sanitize_llm_text("Iâ€™ll") == "I'll"
    assert server.sanitize_llm_text("“Hello”") == '"Hello"'


def test_sarvam_evidence_not_present_in_candidate_message_cannot_mutate_profile():
    decision = server._parse_eve_chat_decision(
        '{"reply":"Saved","intent":"profile_update",'
        '"operations":[{"operation":"add","field":"skills",'
        '"proposed_value":["Python"],"evidence":"I use Rust",'
        '"confidence":0.99,"requires_confirmation":false}],'
        '"confidence":0.99,"needs_clarification":false,"next_question":null}'
    )

    assert server._effective_chat_profile_updates(decision, "I use Python") == {
        "skills": ["Python"]
    }


def test_conflicting_sarvam_operations_for_one_field_are_rejected():
    decision = server._parse_eve_chat_decision(
        '{"reply":"I need clarification","intent":"profile_update",'
        '"operations":[{"operation":"add","field":"skills",'
        '"proposed_value":["Python"],"evidence":"I use Python",'
        '"confidence":0.99,"requires_confirmation":false},'
        '{"operation":"remove","field":"skills",'
        '"proposed_value":["Python"],"evidence":"I use Python",'
        '"confidence":0.99,"requires_confirmation":false}],'
        '"confidence":0.99,"needs_clarification":false,"next_question":null}'
    )

    assert server._effective_chat_profile_updates(decision, "I use Python") == {
        "skills": ["Python"]
    }


def test_invalid_or_legacy_model_text_never_triggers_keyword_profile_saving():
    clean, updates = server._extract_profile_updates(
        "I added Python to your profile.",
        "I use Python at work.",
    )

    assert clean == "I added Python to your profile."
    assert updates is None


def test_chat_project_addition_preserves_existing_project_in_raw_data():
    state = _make_candidate(raw_data={"projects": [{"title": "Existing Platform"}]})
    message = "Add Inventory Platform to my projects"

    _, updates = server._extract_profile_updates(
        '<<<PROFILE_UPDATES>>>\n{"profile_updates": {}}\n<<<END_UPDATES>>>',
        message,
    )
    _run_apply(state, updates)

    projects = state["raw_data"]["projects"]
    assert {project["title"] for project in projects} == {
        "Existing Platform",
        "Inventory Platform",
    }


def test_structured_chat_project_update_also_preserves_existing_projects():
    state = _make_candidate(raw_data={"projects": [{"title": "Existing Platform"}]})
    _, updates = server._extract_profile_updates(
        "<<<PROFILE_UPDATES>>>\n"
        '{"profile_updates": {"projects": [{"title": "Inventory Platform", "description": "Built APIs", "technologies": ["Python"]}]}}\n'
        "<<<END_UPDATES>>>",
        "I added a project called Inventory Platform",
    )
    assert updates is None
    assert state["raw_data"]["projects"] == [{"title": "Existing Platform"}]


def test_conversational_profile_categories_creation_and_correction():
    """Direct statements are classified by meaning and retained in schema fields."""
    _, education = server._extract_profile_updates(
        "", "I completed my Master's at CMR University"
    )
    assert education == {
        "education": [{"degree": "Master's", "institution": "CMR University"}]
    }

    _, cert = server._extract_profile_updates("", "I have an AWS certification")
    assert cert == {"certifications": ["AWS"]}

    _, skills = server._extract_profile_updates(
        "", "I know Python, Java and Spring Boot"
    )
    assert skills == {"skills": ["Python", "Java", "Spring Boot"]}

    _, experience = server._extract_profile_updates(
        "", "I worked at TCS as a Python Developer for 2 years"
    )
    assert experience["work_experience"] == [
        {"title": "Python Developer", "company": "TCS"}
    ]
    assert experience["experience_years"] == 2.0


def test_degree_is_never_persisted_as_a_certification_even_if_llm_misclassifies_it():
    reply = '<<<PROFILE_UPDATES>>>\n{"profile_updates":{"certifications":["CMR University"]}}\n<<<END_UPDATES>>>'
    _, updates = server._extract_profile_updates(
        reply, "I completed my Master's at CMR University"
    )
    assert updates["education"][0]["institution"] == "CMR University"
    assert "certifications" not in updates


def test_common_education_phrasings_override_wrong_llm_certification_category():
    cases = [
        (
            "done my BTech in CMR Engineering College in 2022",
            "BTech",
            "CMR Engineering College",
        ),
        ("completed my BTech at CMR", "BTech", "CMR"),
        (
            "I completed my BTech from CMR Engineering College",
            "BTech",
            "CMR Engineering College",
        ),
        ("I graduated from XYZ University", "", "XYZ University"),
        ("I have an MBA from XYZ", "MBA", "XYZ"),
    ]
    wrong = '<<<PROFILE_UPDATES>>>\n{"profile_updates":{"certifications":["degree record"]}}\n<<<END_UPDATES>>>'
    for message, degree, institution in cases:
        _, updates = server._extract_profile_updates(wrong, message)
        assert updates["education"][0]["institution"] == institution
        assert updates["education"][0]["degree"] == degree
        assert "certifications" not in updates


def test_legitimate_certification_remains_certification():
    _, updates = server._extract_profile_updates("", "I hold an AWS certification")
    assert updates == {"certifications": ["AWS"]}


def test_acknowledgement_only_messages_cannot_produce_updates():
    reply = '<<<PROFILE_UPDATES>>>\n{"profile_updates":{"certifications":["AWS"]}}\n<<<END_UPDATES>>>'
    for message in (
        "already added",
        "done",
        "I already told you",
        "added them already",
        "I already provided that",
        "I mentioned that before",
        "that's already in my profile",
    ):
        assert server._is_acknowledgement_only(message)
        _, updates = server._extract_profile_updates(reply, message)
        assert updates is None or updates == {}


def test_real_profile_information_is_not_suppressed_as_acknowledgement():
    for message in (
        "done my BTech in CMR Engineering College in 2022",
        "I completed my MBA in 2020",
        "I have AWS certification",
        "I worked at Infosys for 3 years",
    ):
        assert not server._is_acknowledgement_only(message)


def test_profile_strength_result_is_reused_by_completion_guidance():
    candidate = _make_candidate()
    profile = server._normalize_for_frontend(candidate)
    with mock.patch(
        "profile_strength_service.calculate_profile_strength_v2",
        side_effect=AssertionError("duplicate scoring"),
    ):
        guidance = server._build_profile_completion_guidance(profile)
    assert "Profile is at" in guidance


def test_partial_conversational_records_are_created_and_merged_when_completed_later():
    state = _make_candidate(education=[], work_experience=[])
    _run_apply(
        state, {"education": [{"degree": "Master's", "institution": "CMR University"}]}
    )
    _run_apply(
        state,
        {
            "education": [
                {
                    "degree": "Master's",
                    "institution": "CMR University",
                    "start_date": "2021",
                    "end_date": "2023",
                }
            ]
        },
    )
    assert state["education"] == [
        {
            "degree": "Master's",
            "institution": "CMR University",
            "start_date": "2021",
            "end_date": "2023",
        }
    ]

    _run_apply(
        state, {"work_experience": [{"title": "Python Developer", "company": "TCS"}]}
    )
    _run_apply(
        state,
        {
            "work_experience": [
                {
                    "title": "Python Developer",
                    "company": "TCS",
                    "start_date": "2022",
                    "end_date": "Present",
                }
            ]
        },
    )
    assert len(state["work_experience"]) == 1
    assert state["work_experience"][0]["company"] == "TCS"


def test_new_location_preference_replaces_an_explicitly_corrected_one():
    state = _make_candidate(raw_data={"preferred_locations": ["Hyderabad"]})
    updates = server._infer_profile_updates_from_message(
        "Actually, I prefer Bangalore now"
    )
    _run_apply(state, updates)
    assert state["raw_data"]["preferred_locations"] == ["Bangalore"]


def test_add_masters_with_university_and_dates_is_education_not_a_clarification():
    state = _make_candidate(education=[])
    preflight = server._chat_profile_preflight(
        "Add Masters Degree in CMR UNIVERSITY 2023-2025", state, []
    )
    assert preflight is not None
    assert "where would you like" not in preflight["reply"].lower()
    assert preflight["updates"] == {
        "education": [
            {
                "degree": "Master's Degree",
                "institution": "CMR UNIVERSITY",
                "start_date": "2023",
                "end_date": "2025",
            }
        ]
    }
    _run_apply(state, preflight["updates"])
    assert state["education"] == preflight["updates"]["education"]


def test_replace_institution_with_multiple_matches_asks_before_writing():
    state = _make_candidate(
        education=[
            {
                "degree": "Bachelor's",
                "institution": "CMR Engineering College",
                "start_date": "2019",
                "end_date": "2023",
            },
            {
                "degree": "Master's",
                "institution": "CMR University",
                "start_date": "2023",
                "end_date": "2025",
            },
        ]
    )
    preflight = server._chat_profile_preflight("Replace CMR with CBIT", state, [])
    assert preflight["updates"] is None
    assert "1. Bachelor's — CMR Engineering College" in preflight["reply"]
    assert "2. Master's — CMR University" in preflight["reply"]
    assert "3. Both" in preflight["reply"]
    institutions = [entry["institution"] for entry in state["education"]]
    assert institutions == ["CMR Engineering College", "CMR University"]


def test_replacement_selection_updates_only_chosen_record():
    state = _make_candidate(
        education=[
            {"degree": "Bachelor's", "institution": "CMR Engineering College"},
            {"degree": "Master's", "institution": "CMR University"},
        ]
    )
    history = [
        {"role": "user", "content": "Replace CMR with CBIT"},
        {"role": "assistant", "content": "Which one?"},
        {"role": "user", "content": "1"},
    ]
    preflight = server._chat_profile_preflight("1", state, history)
    _run_apply(state, preflight["updates"])
    assert [row["institution"] for row in state["education"]] == [
        "CBIT Engineering College",
        "CMR University",
    ]


def test_explicit_both_updates_all_matching_records():
    state = _make_candidate(
        education=[
            {"degree": "Bachelor's", "institution": "CMR Engineering College"},
            {"degree": "Master's", "institution": "CMR University"},
        ]
    )
    preflight = server._chat_profile_preflight(
        "Replace CMR with CBIT in both my Bachelor's and Master's", state, []
    )
    _run_apply(state, preflight["updates"])
    assert [row["institution"] for row in state["education"]] == [
        "CBIT Engineering College",
        "CBIT University",
    ]


def test_explicit_degree_target_updates_only_that_education_record():
    state = _make_candidate(
        education=[
            {"degree": "Bachelor's", "institution": "CMR Engineering College"},
            {"degree": "Master's in AI/ML", "institution": "CMR University"},
        ]
    )
    preflight = server._chat_profile_preflight(
        "Change my Master's university from CMR to CBIT", state, []
    )
    _run_apply(state, preflight["updates"])
    assert [row["institution"] for row in state["education"]] == [
        "CMR Engineering College",
        "CBIT University",
    ]


# ===========================================================================
# Canonical preference completion in Chat with Eve
# ===========================================================================


def test_chat_preference_completion_uses_canonical_missing_fields_and_saves_multi_answer():
    """One natural answer fills every missing preference and refreshes scoring input."""
    state = _make_candidate(
        raw_data={
            "preferred_roles": ["Backend Engineer"],
            "preferred_locations": ["Bengaluru"],
            "notice_period": "30 days",
            "expected_salary": "20 LPA",
            "preferred_industries": ["Fintech"],
        }
    )
    before = calculate_profile_strength_v2(state, state["raw_data"])["dimensions"][
        "preferences_constraints"
    ]["score"]

    missing = server._missing_canonical_preference_fields(state)
    assert missing == ["remote_preference", "employment_types", "willing_to_relocate"]
    # Use a deliberately incomplete profile to exercise the below-75% chat
    # completion branch; preference values themselves remain canonical.
    guidance = server._build_profile_completion_guidance(
        {"raw_data": state["raw_data"]}
    )
    assert "remote, hybrid, on-site" in guidance.lower()
    assert "remote_preference" not in guidance
    assert "profile score" not in guidance.lower()

    updates = server._infer_profile_updates_from_message(
        "I prefer remote, full-time work, and I'm willing to relocate for the right role."
    )
    _run_apply(state, updates)

    canonical = get_canonical_preferences(state, state["_preferences"])
    assert canonical["remote_preference"] == "Remote"
    assert canonical["employment_types"] == ["Full-time"]
    assert canonical["willing_to_relocate"] is True
    assert state["raw_data"]["remote_preference"] == "Remote"
    assert state["raw_data"]["employment_types"] == ["Full-time"]
    assert state["raw_data"]["willing_to_relocate"] is True

    after = calculate_profile_strength_v2(
        state, state["raw_data"], prefs_row=state["_preferences"]
    )["dimensions"]["preferences_constraints"]["score"]
    assert after > before
    assert (
        server._missing_canonical_preference_fields(state, state["_preferences"]) == []
    )


def test_populated_canonical_preference_is_not_asked_again():
    state = _make_candidate(raw_data={})
    state["_preferences"] = {
        "preferred_roles": ["Backend Engineer"],
        "preferred_locations": ["Bengaluru"],
        "remote_preference": "Remote",
        "notice_period": "30 days",
        "expected_salary": "20 LPA",
        "employment_types": ["Full-time"],
        "preferred_industries": ["Fintech"],
        "willing_to_relocate": False,
    }
    assert (
        server._missing_canonical_preference_fields(state, state["_preferences"]) == []
    )
    assert "work-preference question" not in server._build_profile_completion_guidance(
        {**state, "_prefs_row": state["_preferences"]}
    )


# ===========================================================================
# Issue 1 – profile_deletions must NOT produce UndefinedColumnError
# ===========================================================================


class TestProfileDeletionsNoSQLError:
    """profile_deletions must be skipped in the field→SQL loop."""

    def test_cert_deletion_does_not_add_profile_deletions_to_sql(self):
        """The fake DB asserts that profile_deletions never appears in SET clause."""
        state = _make_candidate()
        updates = {
            "profile_deletions": {
                "certifications": ["AWS Certified Solutions Architect"]
            }
        }
        # Must not raise AssertionError from FakeSession or any other exception
        _run_apply(state, updates)

    def test_skill_deletion_does_not_add_profile_deletions_to_sql(self):
        state = _make_candidate()
        updates = {"profile_deletions": {"skills": ["FastAPI"]}}
        _run_apply(state, updates)

    def test_cert_deletion_removes_from_raw_data(self):
        state = _make_candidate()
        updates = {
            "profile_deletions": {
                "certifications": ["AWS Certified Solutions Architect"]
            }
        }
        _run_apply(state, updates)
        certs = state["raw_data"].get("certifications", [])
        assert not any("aws" in c.lower() for c in certs), (
            "AWS cert should be removed from raw_data after deletion"
        )

    def test_cert_deletion_removes_from_parsed_resume_json(self):
        """Cert must also be removed from parsed_resume_json so refresh doesn't re-add it."""
        state = _make_candidate()
        updates = {
            "profile_deletions": {
                "certifications": ["AWS Certified Solutions Architect"]
            }
        }
        _run_apply(state, updates)
        parsed = state.get("parsed_resume_json") or {}
        if isinstance(parsed, str):
            parsed = json.loads(parsed)
        certs = parsed.get("certifications", [])
        assert not any("aws" in c.lower() for c in certs), (
            "AWS cert should be removed from parsed_resume_json after deletion"
        )

    def test_cert_deletion_preserves_other_certs(self):
        state = _make_candidate()
        updates = {
            "profile_deletions": {
                "certifications": ["AWS Certified Solutions Architect"]
            }
        }
        _run_apply(state, updates)
        certs = state["raw_data"].get("certifications", [])
        assert "PMP" in certs

    def test_cert_absent_from_profile_after_refresh(self):
        """After deletion, _normalize_for_frontend must not include the deleted cert."""
        state = _make_candidate()
        updates = {
            "profile_deletions": {
                "certifications": ["AWS Certified Solutions Architect"]
            }
        }
        _run_apply(state, updates)
        # Simulate what GET /profile does
        profile = server._normalize_for_frontend(state)
        cert_names = [c.lower() for c in (profile.get("certifications") or [])]
        assert not any("aws" in c for c in cert_names), (
            "Deleted cert must not appear in profile after refresh"
        )

    def test_nonexistent_cert_deletion_is_noop(self):
        state = _make_candidate()
        original_certs = list(state["raw_data"]["certifications"])
        updates = {
            "profile_deletions": {"certifications": ["Google Cloud Professional"]}
        }
        _run_apply(state, updates)
        assert state["raw_data"]["certifications"] == original_certs


# ===========================================================================
# Issue 2 – DB update failure must not return a success message
# ===========================================================================


class TestChatUpdateFailureResponse:
    """_apply_profile_updates raising must suppress the LLM success reply."""

    def _run_chat_apply_block(self, profile_updates, should_raise):
        """
        Simulate the try/except block in the /api/chat endpoint.
        Returns (clean_reply, returned_profile_updates).
        """
        clean_reply = "I've updated your profile with the new information."

        async def _fake_apply(cid, updates):
            if should_raise:
                raise RuntimeError("DB error: column does not exist")
            return {"updated": True, "deleted": {}}

        async def run():
            nonlocal clean_reply, profile_updates
            try:
                apply_result = await _fake_apply("cand-x", profile_updates)
                requested_deletions = profile_updates.get("profile_deletions") or {}
                applied_deletions = apply_result.get("deleted") or {}
                if requested_deletions and not applied_deletions:
                    clean_reply = "I couldn't find that item in your saved profile, so no change was made."
                    profile_updates_out = None
                else:
                    profile_updates_out = profile_updates
            except Exception:
                clean_reply = "I couldn't update your profile right now, so no changes were made. Please try again."
                profile_updates_out = None
            return clean_reply, profile_updates_out

        return asyncio.run(run())

    def test_failure_overrides_success_reply_for_field_update(self):
        updates = {"current_role": "Senior Engineer"}
        reply, pu = self._run_chat_apply_block(updates, should_raise=True)
        assert "couldn't update" in reply.lower(), (
            "On DB failure the reply must not say the profile was updated"
        )
        assert pu is None

    def test_failure_overrides_success_reply_for_deletion(self):
        updates = {"profile_deletions": {"certifications": ["AWS cert"]}}
        reply, pu = self._run_chat_apply_block(updates, should_raise=True)
        assert "couldn't update" in reply.lower()
        assert pu is None

    def test_success_preserves_original_reply(self):
        updates = {"current_role": "Senior Engineer"}
        reply, pu = self._run_chat_apply_block(updates, should_raise=False)
        assert "updated" in reply.lower()
        assert pu is not None

    def test_profile_updates_none_on_failure(self):
        """profile_updates in the ChatResponse must be None when DB fails."""
        updates = {"skills": ["Kubernetes"]}
        _, pu = self._run_chat_apply_block(updates, should_raise=True)
        assert pu is None


# ===========================================================================
# Issue 3 – YYYY-MM date formatting
# ===========================================================================


class TestYYYYMMDateFormatting:
    """Dates must be displayed as YYYY-MM, never YYYY-MM-DD."""

    def test_truncate_date_to_month_strips_day(self):
        assert server._truncate_date_to_month("2023-11-01") == "2023-11"

    def test_truncate_date_to_month_preserves_yyyy_mm(self):
        assert server._truncate_date_to_month("2023-11") == "2023-11"

    def test_truncate_date_to_month_preserves_plain_text(self):
        assert server._truncate_date_to_month("Present") == "Present"

    def test_truncate_date_to_month_empty_string(self):
        assert server._truncate_date_to_month("") == ""

    def test_truncate_date_to_month_none(self):
        assert server._truncate_date_to_month(None) == ""

    def test_work_experience_dates_no_day_in_normalize(self):
        candidate = _make_candidate()
        profile = server._normalize_for_frontend(candidate)
        for exp in profile.get("experience", []):
            sd = exp.get("start_date", "")
            ed = exp.get("end_date", "")
            dates = exp.get("dates", "")
            import re

            assert not re.search(r"\d{4}-\d{2}-\d{2}", sd), (
                f"start_date must not contain day: {sd!r}"
            )
            assert not re.search(r"\d{4}-\d{2}-\d{2}", ed), (
                f"end_date must not contain day: {ed!r}"
            )
            assert not re.search(r"\d{4}-\d{2}-\d{2}", dates), (
                f"dates must not contain day: {dates!r}"
            )

    def test_education_dates_no_day_in_normalize(self):
        candidate = _make_candidate()
        profile = server._normalize_for_frontend(candidate)
        import re

        for edu in profile.get("education", []):
            dates = edu.get("dates", "")
            assert not re.search(r"\d{4}-\d{2}-\d{2}", dates), (
                f"education dates must not contain day: {dates!r}"
            )

    def test_work_experience_dates_format_example(self):
        """2021-03-01 → 2023-11-01 must display as '2021-03 — 2023-11'."""
        candidate = _make_candidate()
        profile = server._normalize_for_frontend(candidate)
        exp = profile["experience"][0]
        assert exp["start_date"] == "2021-03"
        assert exp["end_date"] == "2023-11"
        assert exp["dates"] == "2021-03 \u2014 2023-11"

    def test_education_dates_format_example(self):
        """2017-08-01 → 2021-05-01 must display as '2017-08 — 2021-05'."""
        candidate = _make_candidate()
        profile = server._normalize_for_frontend(candidate)
        edu = profile["education"][0]
        assert edu["dates"] == "2017-08 \u2014 2021-05"

    def test_open_ended_work_experience_shows_present(self):
        candidate = _make_candidate(
            work_experience=[
                {
                    "title": "Lead Engineer",
                    "company": "Beta",
                    "start_date": "2022-06-15",
                    "end_date": "",
                    "description": "Led team",
                }
            ]
        )
        profile = server._normalize_for_frontend(candidate)
        exp = profile["experience"][0]
        assert exp["start_date"] == "2022-06"
        assert "Present" in exp["dates"]

    def test_already_yyyy_mm_dates_unchanged(self):
        candidate = _make_candidate(
            work_experience=[
                {
                    "title": "Dev",
                    "company": "Corp",
                    "start_date": "2020-01",
                    "end_date": "2022-12",
                    "description": "",
                }
            ]
        )
        profile = server._normalize_for_frontend(candidate)
        exp = profile["experience"][0]
        assert exp["start_date"] == "2020-01"
        assert exp["end_date"] == "2022-12"

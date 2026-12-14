"""Voice intake builds a clean profile: no paraphrase pile-up, no phantom roles."""

from app.profile.availability import is_start_timing
from app.profile.experience_text import dedupe_description
from server import _clean_voice_availability, _merge_voice_into_profile

FULLER = (
    "Worked on n8n automation and later asked to move into Python to build dashboards."
)


def test_reworded_repeats_of_one_fact_are_kept_once():
    text = (
        "Worked on n8n automation. "
        "Later asked to move on to Python and build dashboards. "
        f"{FULLER} "
        "Worked on n8n and was later asked to move to Python to build dashboards."
    )
    assert dedupe_description(text) == FULLER


def test_distinct_facts_with_shared_words_are_both_kept():
    assert (
        dedupe_description("Built REST APIs with FastAPI. Built REST APIs with Flask.")
        == "Built REST APIs with FastAPI. Built REST APIs with Flask."
    )
    assert dedupe_description("Led a team of 5. Led a team of 12.") == (
        "Led a team of 5. Led a team of 12."
    )


def test_dedupe_is_idempotent():
    text = (
        "Built an AI interviewer platform. "
        "Built an AI interviewer platform for Viral Bug."
    )
    once = dedupe_description(text)
    assert once == "Built an AI interviewer platform for Viral Bug."
    assert dedupe_description(once) == once


def test_job_search_status_is_not_availability():
    status = "Open to both full-time and contract roles; no offers currently"
    assert not is_start_timing(status)
    assert _clean_voice_availability({"availability": status}) == {}
    for stated in ("Immediately", "30 days notice", "2 months", "from March 2027"):
        assert is_start_timing(stated)
        assert _clean_voice_availability({"availability": stated}) == {
            "availability": stated
        }


def _resume_profile():
    return {
        "name": "Test",
        "skills": ["Python"],
        "raw_data": {},
        "work_experience": [
            {
                "title": "AI Automation Engineer / Python Developer",
                "company": "Viral Bug / Pontis One",
                "start_date": "Aug 2025",
                "end_date": "Present",
                "description": "Built AI agents with OpenAI and Gemini APIs.",
            },
            {
                "title": "AWS DevOps Intern",
                "company": "Cloud Co",
                "start_date": "Jan 2024",
                "end_date": "Jun 2024",
                "description": "Automated deployments.",
            },
        ],
    }


def test_undated_voice_fragments_do_not_become_present_roles():
    voice = {
        "work_experience": [
            {
                "title": "AI automation engineer and Python developer",
                "company": "Freelancer",
                "end_date": "Present",
                "description": "Worked as a freelancer on AI automation.",
            },
            {
                "title": "Freelancer",
                "end_date": "Present",
                "description": "Built a renewable management system.",
            },
        ]
    }
    merged = _merge_voice_into_profile(_resume_profile(), voice)
    roles = merged["work_experience"]
    assert len(roles) == 2
    assert {role["company"] for role in roles} == {"Viral Bug / Pontis One", "Cloud Co"}
    assert all("freelancer" not in role["description"].lower() for role in roles)


def test_undated_voice_detail_enriches_the_matching_resume_role():
    voice = {
        "work_experience": [
            {
                "title": "AI Automation Engineer",
                "company": "Viral Bug",
                "description": (
                    "Built an AI interviewer platform that saved 30 hours a week."
                ),
            }
        ]
    }
    merged = _merge_voice_into_profile(_resume_profile(), voice)
    assert len(merged["work_experience"]) == 2
    viral_bug = merged["work_experience"][0]
    assert "AI interviewer" in viral_bug["description"]
    assert "OpenAI and Gemini" in viral_bug["description"]


def test_dated_freelance_role_is_still_added():
    voice = {
        "work_experience": [
            {
                "title": "n8n Workflow Developer",
                "company": "Freelance",
                "start_date": "January 2023",
                "end_date": "July 2025",
                "description": "Built workflows for clients.",
            }
        ]
    }
    merged = _merge_voice_into_profile(_resume_profile(), voice)
    assert len(merged["work_experience"]) == 3

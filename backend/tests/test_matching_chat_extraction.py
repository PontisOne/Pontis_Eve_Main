from pathlib import Path

from app.services import candidate_recommendation_service as recommendations


def test_chat_matching_classifiers_and_context_formatting_are_feature_owned():
    assert recommendations.is_job_search_request("Please show me matching jobs")
    assert recommendations.is_preference_update_with_job_search(
        "I am interested in backend roles, show me jobs"
    )

    rendered = recommendations.format_jobs_for_context(
        [
            {
                "title": "Backend Engineer",
                "company": "Example Co",
                "location": "Remote",
                "salary": "$100k",
                "description": "Build APIs",
                "match_score": 0.91,
            }
        ]
    )
    assert "Backend Engineer at Example Co" in rendered
    assert "91%" in rendered


def test_server_chat_uses_recommendation_service_for_persistence_and_ranking():
    source = (Path(__file__).parents[1] / "server.py").read_text(encoding="utf-8")
    chat_source = source.split("# If the user is explicitly asking for job matches", 1)[1]
    chat_source = chat_source.split("    system_prompt = EVE_SYSTEM_TEMPLATE", 1)[0]
    assert "retrieve_chat_matches(" in chat_source
    assert "SELECT cjr.match_score" not in chat_source

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.job_ingestion.normalize import _metadata


def test_unlabelled_description_skills_are_general_not_mandatory():
    result = _metadata(
        {"skills_required": []},
        "generic",
        description=(
            "Our infrastructure uses AWS, Kubernetes, Redis, and Kafka. "
            "Python is required."
        ),
        skills_required=["Python"],
    )

    assert result["skills_required"] == ["Python"]
    assert set(result["skills"]) >= {"Python", "AWS", "Kubernetes", "Redis"}
    assert "Kafka" not in result["skills_required"]


def test_labelled_required_skills_remain_mandatory_and_deduplicated():
    result = _metadata(
        {"skills_required": []},
        "generic",
        description="Required Skills: Python, PostgreSQL, Docker",
        skills_required=["postgres"],
    )

    assert result["skills_required"] == ["PostgreSQL", "Python", "Docker"]

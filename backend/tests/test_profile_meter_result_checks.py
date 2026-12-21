"""Profile Meter: result numbers and role-skill matching are judged fairly.

* A year, date or tool version is not a measured result ("Python 3 since
  2021"), but a real count, percentage, amount, rank or grade still is.
* A required competency counts as shown when the role evaluator spells it
  differently ("ReactJS" vs "React"), and exact matches still count.
"""

from __future__ import annotations

import pytest
from app.profile.profile_meter import _competency_shown, _has_result_number


@pytest.mark.parametrize(
    "text",
    [
        "Worked with Python 3 since 2021",
        "Built APIs in Java 8, 2019-2022",
        "Migrated to HTML5 and ES6 on AWS S3/EC2",
        "Jan 2020 - Mar 2023, Q3 planning",
        "ISO 27001 and ITIL 4 compliance",
        "Used React 18 and Node 18",
        "C++17 codebase, .NET 6",
        "Upgraded the service to v2.1",
        "Working here since 01/2021",
        "",
    ],
)
def test_years_dates_and_versions_are_not_results(text):
    assert _has_result_number(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "Cut latency by 40%",
        "Led a team of 5 engineers",
        "Served 2000 customers",
        "Saved $2000 every month",
        "Grew revenue to 2.5 crore",
        "Reduced load time to 200ms",
        "Achieved 10x throughput",
        "Ranked 1st in the hackathon",
        "Graduated with CGPA 8.5",
        "Onboarded 2,000+ users in 2023",
        "Processed 5k orders daily",
        "Rated 4.8/5 by clients",
        "Managed 3 projects in 2022",
    ],
)
def test_real_measures_still_count(text):
    assert _has_result_number(text) is True


@pytest.mark.parametrize(
    ("required", "demonstrated"),
    [
        ("SQL", ["SQL"]),
        ("React", ["ReactJS"]),
        ("PostgreSQL", ["Postgres"]),
        ("Node.js", ["NodeJS"]),
        ("React", ["Frontend development with React"]),
        ("Stakeholder communication", ["Communication with stakeholders"]),
    ],
)
def test_required_competency_matches_other_spellings(required, demonstrated):
    assert _competency_shown(required, demonstrated) is True


@pytest.mark.parametrize(
    ("required", "demonstrated"),
    [
        ("Java", ["JavaScript"]),
        ("Machine learning model deployment", ["Machine learning"]),
        ("Data analysis", ["Data"]),
        ("Kubernetes", []),
    ],
)
def test_unrelated_or_partial_competency_does_not_match(required, demonstrated):
    assert _competency_shown(required, demonstrated) is False

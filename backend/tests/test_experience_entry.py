"""Date checks for candidate supplied experience entries."""

import pytest
from pydantic import ValidationError

from app.profile.experience_entry import overlaps
from app.profile.router import AddExperienceRequest


def test_overlaps_saved_month_and_year_formats():
    roles = [
        {"title": "Engineer", "company": "Acme", "dates": "Jan 2022 - Mar 2024"},
        {"title": "Analyst", "company": "Beta", "dates": "2018 - 2020"},
    ]
    assert overlaps(roles, "2024-03", "2024-06") == [
        "Engineer at Acme (Jan 2022 - Mar 2024)"
    ]
    assert overlaps(roles, "2021-01", "2021-12") == []


def test_invalid_reverse_dates_are_rejected():
    with pytest.raises(ValidationError):
        AddExperienceRequest(
            title="Engineer",
            company="Acme",
            start_date="2024-06",
            end_date="2024-01",
            description="Built internal systems.",
        )

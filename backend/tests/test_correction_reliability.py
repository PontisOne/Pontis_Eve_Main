from __future__ import annotations

from app.chat import service
from app.profile.intelligence import build_candidate_intelligence


def test_explicit_correction_overrides_only_the_named_profile_field():
    profile = {
        "experience_years": 3,
        "location": "Bangalore",
        "current_company": "Acme",
        "certifications": ["AWS"],
    }
    result = service._detect_explicit_correction_updates(
        "I said 3 years, but actually I have 5 years. My location is Hyderabad, not Bangalore.",
        profile,
    )
    assert result["updates"] == {"experience_years": 5.0, "location": "Hyderabad"}
    assert result["remove"] == {}


def test_correction_does_not_guess_when_multiple_narrative_facts_match():
    profile = {
        "raw_data": {
            "narrative_facts": [
                {"category": "achievement", "value": "A"},
                {"category": "achievement", "value": "B"},
            ]
        }
    }
    result = service._detect_explicit_correction_updates("Actually, that achievement was different.", profile)
    assert result["updates"] == {}
    assert result["remove"] == {}


def test_narrative_correction_message_is_marked_as_correction():
    raw = (
        '{"narrative_facts": [{"category": "achievement", '
        '"value": "Reduced costs", "evidence": "I reduced costs", '
        '"confidence": 0.9}]}'
    )
    facts = service._parse_narrative_fact_proposals(
        raw, "Actually, I reduced costs by 20 percent."
    )
    assert facts[0]["is_correction"] is True


def test_superseded_narrative_facts_are_excluded_from_intelligence_and_search_brief():
    profile = {
        "raw_data": {
            "narrative_facts": [
                {
                    "category": "achievement",
                    "value": "Old claim",
                    "evidence": "old",
                    "verification_status": "superseded",
                },
                {
                    "category": "achievement",
                    "value": "Corrected claim",
                    "evidence": "corrected",
                    "verification_status": "candidate_stated",
                },
            ]
        }
    }
    intelligence = build_candidate_intelligence(profile)
    values = [item.value for item in intelligence.narrative_facts]
    assert values == ["Corrected claim"]
    assert all(item.value != "Old claim" for item in intelligence.search_brief.domain_expertise)

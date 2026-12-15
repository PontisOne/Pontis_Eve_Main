"""Going back to an earlier narrative fact reactivates it."""

from __future__ import annotations

from app.chat import service


def _fact(fact_id: str, value: str, status: str = "candidate_stated") -> dict:
    return {
        "fact_id": fact_id,
        "category": "career_aspirations",
        "value": value,
        "verification_status": status,
    }


def test_reverting_to_an_earlier_value_reactivates_it() -> None:
    first = _fact("x", "Product management", "superseded")
    first["superseded_by"] = "y"
    second = _fact("y", "Data science")
    second["supersedes_fact_id"] = "x"
    existing = [first, second]

    revived = service._reactivate_superseded_fact(
        existing, ("career_aspirations", "product management"), "now"
    )

    assert revived is first
    assert first["verification_status"] == "candidate_stated"
    assert first["superseded_by"] is None
    assert first["supersedes_fact_id"] == "y"
    assert second["verification_status"] == "superseded"
    assert second["superseded_by"] == "x"


def test_a_current_fact_is_not_reactivated_again() -> None:
    existing = [_fact("x", "Product management")]
    assert (
        service._reactivate_superseded_fact(
            existing, ("career_aspirations", "product management"), "now"
        )
        is None
    )


def test_an_ambiguous_revert_changes_nothing() -> None:
    old = _fact("x", "Product management", "superseded")
    existing = [old, _fact("y", "Data science"), _fact("z", "Design")]
    assert (
        service._reactivate_superseded_fact(
            existing, ("career_aspirations", "product management"), "now"
        )
        is None
    )
    assert old["verification_status"] == "superseded"

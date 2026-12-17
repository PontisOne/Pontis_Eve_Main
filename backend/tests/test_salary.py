"""Pay expectations: tidy wording, doubts to ask about, and the reply to them."""

from __future__ import annotations

import pytest

import candidate_job_matching_service as matching
from app.profile import salary

CANADA = {"location": "Toronto, ON", "preferred_locations": []}
INDIA = {"location": "Pune", "preferred_locations": ["Bengaluru"]}


@pytest.mark.parametrize(
    ("said", "saved"),
    [
        ("around 5 lakhs per annum", "₹5 LPA"),
        ("around 5 lakh CTC", "₹5 LPA"),
        ("approx 12lpa", "₹12 LPA"),
        ("8-10 lpa", "₹8–10 LPA"),
        ("around 5lakhs", "₹5 lakh"),
        ("1 lakh rupes", "₹1 lakh"),
        ("1.5L per month", "₹1.5 lakh per month"),
        ("roughly ₹50,000 per month", "₹50,000 per month"),
        ("500000 rupees", "₹5 lakh"),
        ("1 crore", "₹1 crore"),
        ("at least 6 lpa", "at least ₹6 LPA"),
        ("about CAD 90k a year", "CAD 90,000 per year"),
        ("$120k-$150k", "$120,000–150,000"),
        ("£50k-£70k", "£50,000–70,000"),
    ],
)
def test_pay_is_written_the_same_way_without_softening_words(
    said: str, saved: str
) -> None:
    assert salary.normalize(said) == saved


@pytest.mark.parametrize("said", ["negotiable", "", "as per company norms"])
def test_pay_without_an_amount_is_kept_as_said(said: str) -> None:
    assert salary.normalize(said) == said


@pytest.mark.parametrize(
    ("said", "view", "question"),
    [
        ("12 LPA", INDIA, None),
        ("₹50,000 per month", INDIA, None),
        (
            "around 5lakhs",
            INDIA,
            "Just to confirm, is that ₹5 lakh a year or a month?",
        ),
        (
            "1 lakh rupes",
            CANADA,
            "Just to confirm, is ₹1 lakh a year or a month, and in Indian rupees "
            "even for jobs in Canada?",
        ),
        (
            "12 LPA",
            CANADA,
            "Just to confirm, do you mean ₹12 LPA in Indian rupees, even for jobs "
            "in Canada?",
        ),
        (
            "90000",
            CANADA,
            "Just to confirm, which currency is 90,000 in, and is that a year or "
            "a month?",
        ),
        ("CAD 90k a year", CANADA, None),
    ],
)
def test_doubts_are_one_short_question(said, view, question) -> None:
    assert salary.doubt(salary.parse(said), view) == question


def test_rupees_are_fine_when_india_is_one_of_the_targets() -> None:
    view = {"location": "Toronto, Canada", "preferred_locations": ["India"]}
    assert salary.doubt(salary.parse("12 LPA"), view) is None


def _asked(question: str) -> list[dict[str, str]]:
    return [{"role": "assistant", "content": question}]


BOTH = (
    "Just to confirm, is ₹1 lakh a year or a month, and in Indian rupees even "
    "for jobs in Canada?"
)


@pytest.mark.parametrize(
    ("reply", "value", "clarification"),
    [
        ("a month", "₹1 lakh per month", None),
        ("per year", "₹1 LPA", None),
        ("1.2 lakh a month", "₹1.2 lakh per month", None),
        ("CAD 70k a year", "CAD 70,000 per year", None),
        # "yes" settles the rupees, not the period.
        ("yes", None, "Just to confirm, is ₹1 lakh a year or a month?"),
        (
            "Canadian dollars",
            None,
            "How much would you expect in Canadian dollars, a year or a month?",
        ),
        # A new amount after the rupees question may be in either currency.
        ("70k", None, "Just to confirm, which currency is 70,000 in?"),
    ],
)
def test_reply_to_the_question_completes_the_pay(reply, value, clarification) -> None:
    result = salary.follow_up(reply, _asked(BOTH))
    assert result == salary.FollowUp(value=value, clarification=clarification)


def test_each_doubt_is_asked_once() -> None:
    period_only = _asked("Just to confirm, is ₹1 lakh a year or a month?")
    assert salary.follow_up("yes", period_only) == salary.FollowUp(value="₹1 lakh")


@pytest.mark.parametrize(
    "recent",
    [
        [],
        _asked("Saved, your pay expectation is ₹5 LPA. Are you open to remote?"),
        _asked("What roles are you looking for next?"),
    ],
)
def test_replies_to_other_messages_are_left_alone(recent) -> None:
    assert salary.follow_up("yes", recent) is None


def test_a_start_date_is_not_read_as_pay() -> None:
    assert salary.follow_up("I can start in 15 days", _asked(BOTH)) is None


def test_currency_named_in_eves_question_fills_a_plain_amount() -> None:
    recent = _asked("How much would you expect in Canadian dollars per year?")
    filled = salary.with_question_context(salary.parse("70k"), recent)
    assert filled.text() == "CAD 70,000 per year"
    assert salary.doubt(filled, CANADA) is None


# ---------------------------------------------------------------------------
# Matching compares pay only in the same currency, and per year
# ---------------------------------------------------------------------------


def test_monthly_pay_is_compared_as_yearly() -> None:
    assert matching._salary_amount("₹1 lakh per month") == (1_200_000, "INR")
    assert matching._salary_amount("12 LPA") == (1_200_000, "INR")


def test_pay_in_different_currencies_is_not_compared() -> None:
    assert not matching._same_salary_currency("INR", "CAD")
    assert matching._same_salary_currency("$", "CAD")
    assert matching._same_salary_currency(None, "INR")


def test_legacy_salary_number_still_reads_lakhs_and_k() -> None:
    assert matching._salary_number("8 LPA") == 800_000
    assert matching._salary_number("$120k-$150k") == 150_000
    assert matching._salary_number("") is None

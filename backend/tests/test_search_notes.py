"""Search notes: what the candidate asked Eve to leave out of their matches."""

from __future__ import annotations

import pytest

import candidate_job_matching_service as matcher
from app.jobs import search_notes

TCS = {"kind": "avoid_company", "value": "TCS"}
JAVA = {"kind": "avoid_keyword", "value": "Java"}
INSURANCE = {"kind": "avoid_industry", "value": "Insurance"}
MORE_SENIOR = {"kind": "level", "value": "more_senior"}
MORE_JUNIOR = {"kind": "level", "value": "more_junior"}


def test_normalize_drops_bad_notes_and_keeps_one_level() -> None:
    notes = search_notes.normalize(
        [
            TCS,
            {"kind": "avoid_company", "value": "tcs"},
            {"kind": "level", "value": "sideways"},
            {"kind": "unknown", "value": "x"},
            {"kind": "avoid_keyword", "value": "  "},
            "not a note",
            MORE_SENIOR,
            MORE_JUNIOR,
        ]
    )
    assert notes == [TCS, MORE_JUNIOR]
    assert search_notes.normalize(None) == []
    assert search_notes.from_raw({"search_notes": [JAVA]}) == [JAVA]
    assert search_notes.from_raw("raw") == []


def test_labels() -> None:
    assert [
        search_notes.label(note)
        for note in (TCS, JAVA, INSURANCE, MORE_SENIOR, MORE_JUNIOR)
    ] == [
        "jobs at TCS",
        "roles mentioning Java",
        "the Insurance industry",
        "junior roles",
        "senior roles",
    ]


@pytest.mark.parametrize(
    ("notes", "job", "expected"),
    [
        ([TCS], {"company_name": "TCS Ltd"}, ["avoid_company"]),
        ([TCS], {"company_name": "Infosys"}, []),
        ([JAVA], {"title": "Java Developer"}, ["avoid_keyword"]),
        ([JAVA], {"title": "JavaScript Developer"}, []),
        (
            [JAVA],
            {"title": "Backend Developer", "skills_required": ["Python", "java"]},
            ["avoid_keyword"],
        ),
        (
            [JAVA],
            {"title": "Backend Developer", "skills_required": [{"name": "Java"}]},
            ["avoid_keyword"],
        ),
        ([INSURANCE], {"industry": "Insurance & Finance"}, ["avoid_industry"]),
        ([MORE_SENIOR], {"title": "Junior Backend Developer"}, ["level"]),
        ([MORE_SENIOR], {"title": "Backend Intern"}, ["level"]),
        ([MORE_SENIOR], {"title": "Backend Developer"}, []),
        ([MORE_JUNIOR], {"title": "Senior Backend Developer"}, ["level"]),
        ([MORE_JUNIOR], {"title": "Backend Developer"}, []),
        (
            [TCS, JAVA],
            {"title": "Java Dev", "company_name": "TCS"},
            ["avoid_company", "avoid_keyword"],
        ),
    ],
)
def test_blocked_by(notes, job, expected) -> None:
    assert search_notes.blocked_by(notes, job, 5.0) == expected


@pytest.mark.parametrize(
    ("note", "bounds", "years", "blocked"),
    [
        # Too junior for 6 years: a job open from 1 year up to 3 is left out.
        (MORE_SENIOR, (1.0, 3.0), 6.0, True),
        # A job for 5+ years still fits someone with 6.
        (MORE_SENIOR, (5.0, None), 6.0, False),
        # A wide range that reaches their level is kept.
        (MORE_SENIOR, (2.0, 8.0), 6.0, False),
        # Too senior for 3 years: a job needing 4+ is left out.
        (MORE_JUNIOR, (4.0, None), 3.0, True),
        (MORE_JUNIOR, (2.0, 5.0), 3.0, False),
        # Unknown experience keeps the job.
        (MORE_SENIOR, (1.0, 3.0), None, False),
        (MORE_SENIOR, (None, None), 6.0, False),
    ],
)
def test_level_uses_the_jobs_experience_range(note, bounds, years, blocked) -> None:
    reasons = search_notes.blocked_by(
        [note], {"title": "Backend Developer"}, years, lambda _job: bounds
    )
    assert bool(reasons) is blocked


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("show me jobs at TCS again", [TCS]),
        ("please stop leaving out Java roles", [JAVA]),
        ("bring junior roles back", [MORE_SENIOR]),
        ("clear my search notes", [TCS, JAVA, MORE_SENIOR]),
        ("I don't want Java roles again", []),
        ("never show TCS again", []),
        ("show me jobs at Infosys again", []),
        ("TCS is bad", []),
    ],
)
def test_to_restore(message, expected) -> None:
    assert search_notes.to_restore(message, [TCS, JAVA, MORE_SENIOR]) == expected


def test_to_restore_needs_notes() -> None:
    assert search_notes.to_restore("clear my search notes", []) == []


def test_matcher_reads_the_notes_and_notices_a_change() -> None:
    candidate = {"raw_data": {"search_notes": [TCS]}}
    assert matcher._build_candidate_signals(candidate)["search_notes"] == [TCS]
    without = matcher._matching_snapshot_hash({"raw_data": {}})
    with_note = matcher._matching_snapshot_hash(candidate)
    assert without != with_note


def test_matcher_job_bounds_read_the_experience_text() -> None:
    assert matcher._job_experience_bounds_for_notes(
        {"title": "Backend Developer", "experience_required": "1-3 years"}
    ) == (1.0, 3.0)

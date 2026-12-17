"""Eve knows the Pontis app: layout, tabs, billing, colours and off-topic replies."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.chat import better_jobs, eve_v3
from app.chat.app_guide import APP_GUIDE
from app.profile import eve_prompts

FRONTEND = Path(__file__).resolve().parents[2] / "frontend" / "src"


def _frontend(relative: str) -> str:
    path = FRONTEND / relative
    if not path.exists():
        pytest.skip(f"frontend source not available: {relative}")
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# The guide is part of every chat prompt
# ---------------------------------------------------------------------------


def test_chat_prompt_carries_the_app_guide_before_the_plan() -> None:
    prompt = eve_v3.chat_system_prompt("RENDERED")
    assert prompt.startswith("RENDERED")
    assert APP_GUIDE in prompt
    assert prompt.index(APP_GUIDE) < prompt.index("# Current conversation plan")
    assert prompt.endswith(eve_v3.SEARCH_PLAN)


def test_scope_guardrail_answers_off_topic_and_returns_to_the_search() -> None:
    assert "Stay on the career conversation" not in eve_prompts.CHAT_PROMPT
    assert "Answer every message." in eve_prompts.CHAT_PROMPT
    assert "bring them back to their search in one line" in eve_prompts.CHAT_PROMPT
    assert "## Questions outside the job search" in APP_GUIDE
    assert "bring them back to their search" in APP_GUIDE
    # The advice limits still hold for off-topic questions.
    assert "no medical, legal, immigration, licensing or financial advice" in APP_GUIDE


def test_help_style_points_app_questions_at_the_guide() -> None:
    note = eve_v3.STYLE_NOTES[eve_v3.HELP_STYLE]
    assert "answer from the app guide" in note
    assert "questions outside the job search" in note


# ---------------------------------------------------------------------------
# What the guide says
# ---------------------------------------------------------------------------


def test_guide_describes_left_middle_and_right_of_the_dashboard() -> None:
    assert "- Left: the sidebar." in APP_GUIDE
    assert "- Middle: this chat with Eve." in APP_GUIDE
    assert "- Right: a large panel" in APP_GUIDE
    assert "- Top bar:" in APP_GUIDE


def test_guide_says_where_billing_is_and_what_it_shows() -> None:
    assert "Billing is in the left sidebar, the last tab" in APP_GUIDE
    assert "payments, subscription, plan, invoice and receipt are Billing" in APP_GUIDE
    for detail in ("Razorpay transaction ID", "payment history", "Upgrade"):
        assert detail in APP_GUIDE


def test_guide_answers_colour_questions_without_a_dark_mode() -> None:
    assert "## Look and colours" in APP_GUIDE
    assert "light theme only; there is no dark mode setting" in APP_GUIDE
    assert "soft purple or lavender" in APP_GUIDE


def test_guide_asks_when_unsure_and_never_invents_features() -> None:
    assert "ask one short question to check, then answer" in APP_GUIDE
    assert "Never guess a location or promise that a feature exists" in APP_GUIDE
    assert "Never invent a page, button, setting or feature." in APP_GUIDE


# ---------------------------------------------------------------------------
# The guide matches the frontend (fails when the UI changes without it)
# ---------------------------------------------------------------------------


def test_sidebar_tabs_match_the_frontend_in_order() -> None:
    sidebar = _frontend("components/Sidebar.jsx")
    labels = re.findall(r'\{ id: "\w+", label: "([^"]+)"', sidebar)
    assert labels, "sidebar tabs not found"
    listed = "the tabs, in this order: " + ", ".join(labels) + "."
    assert listed in APP_GUIDE


def test_billing_price_and_plan_benefits_match_the_frontend() -> None:
    assert "₹3,000 / 3 months" in _frontend("components/BillingPage.jsx")
    dashboard = _frontend("pages/Dashboard.jsx")
    assert "Daily free limit of 3 jobs reached" in dashboard
    for benefit in (
        "at least 50 newly posted jobs every day",
        "Priority Tag",
        "free mock interviews whenever a company shortlists you",
    ):
        assert benefit in dashboard
    assert "₹3,000 / 3 months" in APP_GUIDE
    assert "at least 50 newly posted jobs every day" in APP_GUIDE
    assert "3 job matches a day" in APP_GUIDE


def test_button_labels_in_the_guide_exist_in_the_frontend() -> None:
    sources = "".join(
        _frontend(path)
        for path in (
            "components/LivingProfile.jsx",
            "components/EarlierMatches.jsx",
            "components/SwipeJobCard.jsx",
            "components/ApplicationFollowUp.jsx",
            "components/CandidateSettingsModal.jsx",
            "components/ChatHub.jsx",
            "pages/ResumeEditor.jsx",
            "pages/Dashboard.jsx",
            "components/Sidebar.jsx",
        )
    )
    for label in (
        "Not for me",
        "Easy Apply",
        "Fix My Resume",
        "Apply Without Customizing",
        "Yes, I Applied",
        "Not Applied Yet",
        "Download PDF",
        "Need Help",
        "Delete Account",
        "Contact Support",
        "Talk to Eve",
        "Pause Eve",
        "Confirm profile change",
        "AI Chat - Eve",
        "Download Updated Resume",
        "Start over",
        "Earlier matches",
        "View plans",
        "Upgrade Now",
        "Pay Now",
        "Improve your profile for better matches",
        "Logout",
    ):
        assert label in sources, label
        assert label in APP_GUIDE, label


def test_frontend_has_no_dark_mode_switch() -> None:
    # The guide tells candidates there is no dark mode; keep that true.
    for path in ("pages/Dashboard.jsx", "components/CandidateSettingsModal.jsx"):
        assert 'classList.toggle("dark"' not in _frontend(path)
        assert "setTheme" not in _frontend(path)


# ---------------------------------------------------------------------------
# App questions reach Eve instead of starting a job search
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "where can I see new jobs?",
        "Where do I find more jobs",
        "where are my new matches",
    ],
)
def test_where_questions_are_not_better_job_requests(message: str) -> None:
    assert not better_jobs.asks_for_better_jobs(message)


@pytest.mark.parametrize(
    "message",
    [
        "Where can I check billing?",
        "what colour is the app",
        "how do I delete my account",
        "What's the capital of France?",
    ],
)
def test_app_and_off_topic_questions_use_help_style(message: str) -> None:
    assert eve_v3.reply_style(message) == eve_v3.HELP_STYLE

"""Requests Eve cannot carry out from the chat, and where the candidate can.

Eve edits the profile from the chat, but some things live only in the app:
the Open to opportunities switch, the photo, document files, job actions,
payments and account settings. For those she says plainly that she cannot do
it here and names the exact place, instead of guessing at an edit.

``unsupported`` recognises the common requests without a model call; the
command planner returns intent "unsupported" for anything else it cannot do.
"""

from __future__ import annotations

import re

_OFF_ON = (
    r"(?:turn|switch|set|toggle|put|make|flip|disable|enable|hide|show|stop"
    r"|start|deactivate|activate|mark)"
)

OPEN_TO_OPPORTUNITIES = (
    "the Open to opportunities switch, just under your name at the top of the "
    "Profile tab in the left sidebar"
)
PHOTO = "your photo at the top of the Profile tab, where you can upload or change it"
RESUME_FILE = (
    "the Documents tab in the left sidebar, where you can view, replace or delete "
    "your resume"
)
CERTIFICATE_FILE = (
    "the Documents tab in the left sidebar, where you can upload, replace or "
    "delete certificates"
)
JOB_ACTIONS = (
    "the job card on the New jobs tab, using its Track, Not for me or Apply buttons"
)
BILLING = "the Billing tab, the last one in the left sidebar"
ACCOUNT = (
    "the menu under your name at the bottom of the left sidebar: Settings has "
    "Need Help and Delete Account, and Logout is right below it"
)

_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            rf"\b(?:{_OFF_ON}|turf|tun|off)\b[^.?!]{{0,40}}\bopen\s+to\s+"
            r"(?:opportunit\w*|oppurtunit\w*|matches)"
            r"|\bopen\s+to\s+(?:opportunit\w*|oppurtunit\w*|matches)\b[^.?!]{0,30}"
            rf"\b(?:off|on|{_OFF_ON})\b"
            r"|\b(?:not|no\s+longer)\s+open\s+to\s+(?:opportunit\w*|matches|offers)\b",
            re.I,
        ),
        OPEN_TO_OPPORTUNITIES,
    ),
    (
        re.compile(
            r"\b(?:change|update|upload|remove|delete|replace|add|set|put)\b[^.?!]{0,30}"
            r"\b(?:photo|picture|pic|dp|avatar|profile\s+image)\b",
            re.I,
        ),
        PHOTO,
    ),
    (
        re.compile(
            r"\b(?:delete|upload|re-?upload|replace|remove|attach)\b[^.?!]{0,25}"
            r"\b(?:my\s+|the\s+|a\s+|new\s+)*(?:resume|cv)\b(?!\s+(?:summary|line|section))",
            re.I,
        ),
        RESUME_FILE,
    ),
    (
        re.compile(
            r"\b(?:delete|upload|re-?upload|replace|attach)\b[^.?!]{0,30}"
            r"\bcertificate\s+(?:file|document|pdf|image|scan)\b"
            r"|\bupload\b[^.?!]{0,30}\bcertificates?\b",
            re.I,
        ),
        CERTIFICATE_FILE,
    ),
    (
        re.compile(
            r"\b(?:track|untrack|bookmark|hide|dismiss|apply\s+(?:for|to))\s+"
            r"(?:the|this|that|these|those)\b[^.?!]{0,40}"
            r"\b(?:job|jobs|role|position|opening|match)\b",
            re.I,
        ),
        JOB_ACTIONS,
    ),
    (
        re.compile(
            r"\b(?:cancel|upgrade|renew|pay\s+for|buy)\b[^.?!]{0,20}"
            r"\b(?:subscription|plan|membership)\b|\bapply\b[^.?!]{0,15}\bcoupon\b"
            r"|\brefund\b",
            re.I,
        ),
        BILLING,
    ),
    (
        re.compile(
            r"\b(?:delete|close|deactivate)\s+(?:my\s+)?account\b|\blog\s*out\b"
            r"|\bsign\s+(?:me\s+)?out\b|\bchange\s+(?:my\s+)?(?:password|email)\b",
            re.I,
        ),
        ACCOUNT,
    ),
)

# Questions ("how do I upload my resume?") are app questions: the app guide
# answers them, and the reply is the same place anyway.
_QUESTION = re.compile(r"^\s*(?:where|how|what|which|can\s+i|could\s+i)\b", re.I)


def unsupported(message: str) -> str | None:
    """Where to do it, when ``message`` asks Eve for something only the app does."""
    text = " ".join((message or "").split())
    if not text or len(text) > 300 or _QUESTION.match(text):
        return None
    for pattern, place in _RULES:
        if pattern.search(text):
            return place
    return None


NOTE = (
    "\nCANNOT BE DONE IN CHAT. The candidate asked for something you cannot do "
    "from this chat. In one short, friendly sentence say you can't do that from "
    "here, then tell them exactly where to do it: {place}. Do not say anything "
    "was changed, do not mention fairness or privacy, and do not ask which "
    "profile field to change. Add a question only if it helps."
)
NOTE_WITHOUT_PLACE = (
    "\nCANNOT BE DONE IN CHAT. The candidate asked for something you cannot do "
    "from this chat. In one short, friendly sentence say you can't do that from "
    "here, then use the app guide to tell them where in the app they can do it. "
    "If the app has no such feature, say so plainly. Do not say anything was "
    "changed, do not mention fairness or privacy, and do not ask which profile "
    "field to change."
)


def note(place: str | None) -> str:
    return NOTE.format(place=place) if place else NOTE_WITHOUT_PLACE

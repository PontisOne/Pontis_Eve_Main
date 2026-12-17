"""Read a pay expectation, write it the same way every time, and spot doubts.

"around 5lakhs per annum" becomes "₹5 LPA" and "1 lakh rupees a month" becomes
"₹1 lakh per month". Words that only soften the amount, such as "around" or
"approx", are dropped. The amount and currency are never converted: only the
candidate's own figure is written down.

Before a chat answer is saved, ``doubt`` says what is still unclear: whether
the amount is a year or a month, which currency it is in, or whether rupees
are meant for jobs outside India. ``follow_up`` then combines the candidate's
short reply ("a year", "yes, rupees") with the amount Eve asked about.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any

import location_matching

YEAR, MONTH, HOUR = "year", "month", "hour"
INR = "INR"
CURRENCY_NAMES = {
    "CAD": "Canadian dollars",
    "USD": "US dollars",
    "GBP": "pounds",
    "EUR": "euros",
    INR: "rupees",
}
_SYMBOLS = {INR: "₹", "GBP": "£", "EUR": "€"}
COUNTRY_NAMES = {
    "IN": "India",
    "CA": "Canada",
    "US": "the US",
    "GB": "the UK",
    "AE": "the UAE",
    "AU": "Australia",
    "SG": "Singapore",
    "DE": "Germany",
}
# Cities candidates often give without a country.
_CITY_COUNTRIES = {
    **{
        city: "IN"
        for city in (
            "bengaluru",
            "bangalore",
            "mumbai",
            "delhi",
            "new delhi",
            "pune",
            "hyderabad",
            "chennai",
            "kolkata",
            "gurugram",
            "gurgaon",
            "noida",
            "ahmedabad",
            "jaipur",
            "kochi",
            "indore",
            "chandigarh",
            "coimbatore",
        )
    },
    **{
        city: "CA"
        for city in (
            "toronto",
            "vancouver",
            "montreal",
            "calgary",
            "ottawa",
            "edmonton",
            "mississauga",
            "brampton",
            "winnipeg",
            "waterloo",
        )
    },
    **{
        city: "US"
        for city in ("new york", "san francisco", "seattle", "austin", "chicago")
    },
    "london": "GB",
    "dubai": "AE",
    "singapore": "SG",
    "sydney": "AU",
    "melbourne": "AU",
}

_NUMBER = r"\d+(?:[.,]\d+)*"
_AMOUNT = re.compile(
    rf"(?P<low>{_NUMBER})\s*(?P<low_unit>k|l|lpa|lakhs?|lacs?|cr|crores?)?"
    rf"(?:\s*(?:-|–|—|to)\s*(?:[$₹£€]|rs\.?|inr|cad|usd)?\s*(?P<high>{_NUMBER}))?"
    r"\s*(?P<unit>k|thousand|l|lpa|lakhs?|lacs?|lakh?s?|cr|crores?|million|mn|m)?\b",
    re.IGNORECASE,
)
_UNIT_VALUES = {
    "k": 1_000,
    "thousand": 1_000,
    "l": 100_000,
    "lpa": 100_000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "lac": 100_000,
    "lacs": 100_000,
    "lak": 100_000,
    "laks": 100_000,
    "cr": 10_000_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
    "million": 1_000_000,
    "mn": 1_000_000,
    "m": 1_000_000,
}
_LAKH_UNITS = {"l", "lpa", "lakh", "lakhs", "lac", "lacs", "lak", "laks"}
_CRORE_UNITS = {"cr", "crore", "crores"}

_CURRENCIES = (
    ("CAD", re.compile(r"\bcad\b|\bc\$|canadian\s+dollars?|\bcdn\b", re.I)),
    ("USD", re.compile(r"\busd\b|\bus\$|us\s+dollars?|american\s+dollars?", re.I)),
    ("GBP", re.compile(r"£|\bgbp\b|\bpounds?\b|\bquid\b", re.I)),
    ("EUR", re.compile(r"€|\beur\b|\beuros?\b", re.I)),
    (
        INR,
        re.compile(
            r"₹|\binr\b|\brs\.?(?=\s|\d|$)|\brup[e]{0,2}s?\b|\brupees?\b|\brupies\b"
            r"|\bindian\s+rupees?\b|\blpa\b|\blakhs?\b|\blacs?\b|\bcrores?\b",
            re.I,
        ),
    ),
)
_DOLLAR = re.compile(r"\$|\bdollars?\b|\bbucks\b", re.I)
_PERIODS = (
    (
        YEAR,
        re.compile(
            r"\blpa\b|\bctc\b|per\s+annum|\bp\.?\s?a\b\.?|\bannual(?:ly)?\b|\byearly\b"
            r"|\b(?:per|a|an|each|every|/)\s*(?:year|yr)\b|/\s*(?:year|yr)\b"
            r"|\bper\s+year\b|\byear\b",
            re.I,
        ),
    ),
    (
        MONTH,
        re.compile(
            r"\bmonthly\b|\bp\.?\s?m\b\.?|\b(?:per|a|each|every)\s+month\b"
            r"|/\s*(?:month|mo)\b|\bmonth\b",
            re.I,
        ),
    ),
    (
        HOUR,
        re.compile(
            r"\bhourly\b|\b(?:per|an|each)\s+(?:hour|hr)\b|/\s*(?:hour|hr)\b", re.I
        ),
    ),
)
_AT_LEAST = re.compile(
    r"\b(?:at\s+least|minimum(?:\s+of)?|min\.?|not\s+less\s+than)\b", re.I
)
_UP_TO = re.compile(r"\b(?:up\s*to|max(?:imum)?(?:\s+of)?|not\s+more\s+than)\b", re.I)
_YES = re.compile(
    r"^\s*(?:yes|yeah|yep|yup|ya|haan?|correct|right|exactly|that'?s\s+(?:right|correct)"
    r"|sure|ok(?:ay)?|confirmed?)\b",
    re.I,
)
_CONFIRMING = re.compile(r"\bconfirm\b", re.I)
_SAVED = re.compile(r"\b(?:saved|updated|added)\b", re.I)


@dataclass(frozen=True)
class Salary:
    """One pay expectation, in the candidate's own amount and currency."""

    low: float
    high: float | None = None
    currency: str | None = None
    period: str | None = None
    # "lakh", "crore" or None: how the candidate counted the amount.
    scale: str | None = None
    qualifier: str | None = None  # "at least" or "up to"
    # The currency was only "$", which may be US or Canadian dollars.
    dollar: bool = False

    def text(self) -> str:
        """The normalized wording saved on the profile."""
        if self.scale == "lakh" and self.currency == INR:
            amount = f"₹{_figure(self.low / 100_000)}"
            if self.high is not None:
                amount += f"–{_figure(self.high / 100_000)}"
            if self.period == YEAR:
                body = f"{amount} LPA"
            else:
                body = f"{amount} lakh" + _period_words(self.period)
        elif self.scale == "crore" and self.currency == INR:
            amount = f"₹{_figure(self.low / 10_000_000)}"
            if self.high is not None:
                amount += f"–{_figure(self.high / 10_000_000)}"
            body = f"{amount} crore" + _period_words(self.period)
        else:
            amount = _money(self.low, self.currency, self.dollar)
            if self.high is not None:
                amount += f"–{_grouped(self.high)}"
            body = amount + _period_words(self.period)
        return f"{self.qualifier} {body}" if self.qualifier else body

    def short(self) -> str:
        """The amount without the period, for a question about the period."""
        return replace(self, period=None, qualifier=None).text()


def _figure(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _grouped(value: float) -> str:
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def _money(value: float, currency: str | None, dollar: bool) -> str:
    if currency in _SYMBOLS:
        return f"{_SYMBOLS[currency]}{_grouped(value)}"
    if currency:
        return f"{currency} {_grouped(value)}"
    if dollar:
        return f"${_grouped(value)}"
    return _grouped(value)


def _period_words(period: str | None) -> str:
    return f" per {period}" if period else ""


def _number(value: str) -> float | None:
    cleaned = value.replace(",", "")
    if cleaned.count(".") > 1:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _currency(text: str) -> tuple[str | None, bool]:
    for code, pattern in _CURRENCIES:
        if pattern.search(text):
            return code, False
    return None, bool(_DOLLAR.search(text))


def _period(text: str) -> str | None:
    for name, pattern in _PERIODS:
        if pattern.search(text):
            return name
    return None


def parse(value: Any) -> Salary | None:
    """Read a pay expectation; None when there is no amount in it."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text or len(text) > 200:
        return None
    match = next(
        (m for m in _AMOUNT.finditer(text) if _number(m.group("low")) is not None),
        None,
    )
    if match is None:
        return None
    low = _number(match.group("low"))
    high = _number(match.group("high")) if match.group("high") else None
    if low is None:
        return None
    unit = (match.group("unit") or match.group("low_unit") or "").casefold()
    multiplier = _UNIT_VALUES.get(unit, 1)
    low *= multiplier
    if high is not None:
        high *= multiplier
        if high < low:
            low, high = high, low
    currency, dollar = _currency(text)
    scale = "lakh" if unit in _LAKH_UNITS else "crore" if unit in _CRORE_UNITS else None
    if scale:
        currency = INR
    elif currency == INR and low >= 100_000 and low % 100_000 == 0:
        # "500000 rupees" reads best as lakhs.
        scale = "lakh"
    qualifier = (
        "at least"
        if _AT_LEAST.search(text)
        else "up to"
        if _UP_TO.search(text)
        else None
    )
    return Salary(
        low=low,
        high=high,
        currency=currency,
        # "12lpa" has no space before "lpa", which still means a year.
        period=YEAR if unit == "lpa" else _period(text),
        scale=scale,
        qualifier=qualifier,
        dollar=dollar and currency is None,
    )


def normalize(value: Any) -> Any:
    """The tidy wording for a pay expectation, or the value unchanged."""
    parsed = parse(value)
    return parsed.text() if parsed else value


def countries(view: dict[str, Any]) -> set[str]:
    """Countries named by the candidate's location and preferred locations."""
    found: set[str] = set()
    places = [view.get("location")]
    preferred = view.get("preferred_locations")
    if isinstance(preferred, list):
        places.extend(preferred)
    for place in places:
        if not isinstance(place, str):
            continue
        for part in re.split(r"[,/;|()]| and ", place):
            name = " ".join(part.split()).casefold()
            if not name or name in {
                "remote",
                "anywhere",
                "hybrid",
                "on-site",
                "onsite",
            }:
                continue
            code = location_matching.country_code(name) or _CITY_COUNTRIES.get(name)
            if code:
                found.add(code)
    return found


def _place(codes: set[str]) -> str:
    names = [COUNTRY_NAMES.get(code, code) for code in sorted(codes)]
    return " or ".join(names[:2])


def doubt(salary: Salary, view: dict[str, Any]) -> str | None:
    """One short question when the pay expectation is not clear enough to save."""
    where = countries(view)
    outside_india = bool(where) and "IN" not in where
    rupees_abroad = salary.currency == INR and outside_india
    no_currency = salary.currency is None
    no_period = salary.period is None
    if no_currency:
        amount = salary.short()
        if no_period:
            return (
                f"Just to confirm, which currency is {amount} in, and is that "
                "a year or a month?"
            )
        return f"Just to confirm, which currency is {salary.text()} in?"
    if rupees_abroad:
        place = _place(where)
        if no_period:
            return (
                f"Just to confirm, is {salary.short()} a year or a month, and in "
                f"Indian rupees even for jobs in {place}?"
            )
        return (
            f"Just to confirm, do you mean {salary.text()} in Indian rupees, "
            f"even for jobs in {place}?"
        )
    if no_period:
        return f"Just to confirm, is that {salary.short()} a year or a month?"
    return None


def _is_money(salary: Salary) -> bool:
    return bool(
        salary.currency
        or salary.dollar
        or salary.scale
        or salary.period
        or salary.low >= 1_000
    )


def with_question_context(salary: Salary, recent: list[dict[str, str]]) -> Salary:
    """Fill a missing currency or period from Eve's own pay question.

    After "How much would you expect in Canadian dollars per year?", a plain
    "70k" means CAD 70,000 per year.
    """
    question = _last_assistant(recent)
    if not question:
        return salary
    if salary.currency is None and not salary.dollar:
        currency, dollar = _currency(question)
        if currency and currency != INR:
            salary = replace(salary, currency=currency)
        elif dollar:
            salary = replace(salary, dollar=True)
    if salary.period is None and not re.search(
        r"\ba\s+year\s+or\s+a\s+month\b|\bmonth\s+or\s+(?:a\s+)?year\b", question, re.I
    ):
        salary = replace(salary, period=_period(question))
    return salary


@dataclass(frozen=True)
class FollowUp:
    """What to do with the reply to Eve's salary question."""

    value: str | None = None
    clarification: str | None = None


def _last_assistant(recent: list[dict[str, str]]) -> str:
    return next(
        (
            str(item.get("content") or "")
            for item in reversed(recent or [])
            if item.get("role") == "assistant"
        ),
        "",
    )


def pending(recent: list[dict[str, str]]) -> Salary | None:
    """The amount Eve's last message asked the candidate to confirm, if any."""
    question = _last_assistant(recent)
    if not question or _SAVED.search(question):
        return None
    if not (
        _CONFIRMING.search(question)
        or _asks_period(question)
        or _asks_currency(question)
    ):
        return None
    if "?" not in question:
        return None
    asked = parse(question)
    if asked is None:
        return None
    # Eve's question names both choices ("a year or a month"); they say
    # nothing about the candidate's answer.
    if re.search(r"\ba\s+year\s+or\s+a\s+month\b|\bwhich\s+currency\b", question, re.I):
        asked = replace(asked, period=None)
    if re.search(r"\bwhich\s+currency\b", question, re.I):
        asked = replace(asked, currency=None, dollar=False)
    return asked


def _asks_currency(question: str) -> bool:
    return bool(re.search(r"\bwhich\s+currency\b|\brupees\b", question, re.I))


def _asks_period(question: str) -> bool:
    return bool(re.search(r"\ba\s+year\s+or\s+a\s+month\b", question, re.I))


def follow_up(message: str, recent: list[dict[str, str]]) -> FollowUp | None:
    """Combine a short reply with the amount Eve asked about.

    Returns None when Eve's last message was not a salary question. A reply
    with its own amount replaces the asked amount. Each doubt is asked about
    once: an answer that leaves it open is saved as it is.
    """
    asked = pending(recent)
    text = " ".join((message or "").split())
    if asked is None or not text or len(text) > 160:
        return None
    question = _last_assistant(recent)
    asked_currency, asked_period = _asks_currency(question), _asks_period(question)
    answer = parse(text)
    if answer is not None and not _is_money(answer):
        # "15 days" or "2 years" is not a pay figure.
        answer = None
    if answer is not None:
        merged = answer
        if merged.currency is None and not merged.dollar:
            if asked_currency:
                # A new amount after "in rupees, even for jobs in Canada?"
                # may be in either currency.
                return FollowUp(clarification=_currency_question(merged))
            merged = replace(merged, currency=asked.currency, dollar=asked.dollar)
        if merged.period is None and not asked_period:
            merged = replace(merged, period=asked.period)
        if merged.period is None and not asked_period:
            return FollowUp(clarification=_period_question(merged))
        return FollowUp(value=merged.text())
    currency, dollar = _currency(text)
    period = _period(text)
    said_yes = bool(_YES.search(text))
    if not (
        currency or dollar or period or said_yes or re.search(r"\bindia\b", text, re.I)
    ):
        return None
    if re.search(r"\bindia\b", text, re.I) and currency is None:
        currency = INR
    if currency and asked.currency and currency != asked.currency:
        # "Canadian dollars" for an amount given in rupees: never convert.
        name = CURRENCY_NAMES.get(currency, currency)
        when = f" per {period}" if period else ", a year or a month"
        return FollowUp(clarification=f"How much would you expect in {name}{when}?")
    merged = replace(
        asked,
        currency=currency or asked.currency,
        dollar=dollar and not (currency or asked.currency),
        period=period or asked.period,
    )
    # Without a new amount, a still-unknown currency is saved as it is, so the
    # candidate is never asked the same thing twice.
    if merged.period is None and (not asked_period or (said_yes and asked_currency)):
        # "yes" to "a year or a month, and in rupees?" only settles the rupees.
        return FollowUp(clarification=_period_question(merged))
    return FollowUp(value=merged.text())


def _currency_question(amount: Salary) -> str:
    return f"Just to confirm, which currency is {amount.short()} in?"


def _period_question(amount: Salary) -> str:
    return f"Just to confirm, is {amount.short()} a year or a month?"

"""Resumes of many layouts, each with the true part of every text it draws.

Used to measure the resume map: formal, modern two-column, graphical
sidebars with icons and skill bars, dense one-line headers, fresher
resumes, timelines with dates in a gutter, paragraphs without bullets,
skills grids, banner headings, unknown sections and multi-page roles.

Labels:
  name | headline | email | phone | location | link
  heading:<section>
  entry:<section>:<n>          a header line of the n-th entry of a section
  bullet:<section>:<n>:<b>     a line of bullet b of entry n (wrapped too)
  body:<section>:<n>           description text of entry n (no bullets)
  text:<section>               paragraph text (summary)
  skill | group                a skill / a "Databases:" category label
  item:<section>:<n>           the n-th item of a simple list
"""

from __future__ import annotations

import io
from collections.abc import Callable
from dataclasses import dataclass, field

import fitz
from reportlab.lib.colors import Color, HexColor, black, white
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

W, H = A4


@dataclass
class Truth:
    text: str
    label: str
    page: int
    baseline: float  # top-down, as PyMuPDF reports it
    x: float


@dataclass
class Sample:
    name: str
    data: bytes
    truth: list[Truth] = field(default_factory=list)
    hints: dict = field(default_factory=dict)


class Pen:
    """A reportlab canvas that records the true label of what it writes."""

    def __init__(self) -> None:
        self.buffer = io.BytesIO()
        self.c = canvas.Canvas(self.buffer, pagesize=A4)
        self.page = 0
        self.truth: list[Truth] = []

    def text(
        self,
        x: float,
        y: float,
        value: str,
        label: str | None = None,
        font: str = "Helvetica",
        size: float = 10,
        color: Color = black,
        right: bool = False,
    ) -> float:
        self.c.setFont(font, size)
        self.c.setFillColor(color)
        if right:
            x = x - self.c.stringWidth(value, font, size)
        self.c.drawString(x, y, value)
        if label:
            self.truth.append(Truth(value.strip(), label, self.page, H - y, x))
        return x + self.c.stringWidth(value, font, size)

    def pieces(
        self,
        x: float,
        y: float,
        pieces: list[tuple[str, str]],
        sep: str = " | ",
        font: str = "Helvetica",
        size: float = 10,
        color: Color = black,
        right: bool = False,
    ) -> None:
        """One drawn string made of several labelled pieces."""
        value = sep.join(text for text, _label in pieces)
        self.c.setFont(font, size)
        if right:
            x = x - self.c.stringWidth(value, font, size)
        self.text(x, y, value, None, font, size, color)
        for text, label in pieces:
            self.truth.append(Truth(text, label, self.page, H - y, x))

    def bullet(
        self,
        x: float,
        y: float,
        lines: list[str],
        label: str,
        glyph: str = "•",
        size: float = 10,
        font: str = "Helvetica",
        leading: float = 13,
        indent: float = 10,
        color: Color = black,
        vector: str | None = None,
    ) -> float:
        """A bullet with wrapped lines; returns the y below it."""
        if vector == "circle":
            self.c.setFillColor(color)
            self.c.circle(x + 2, y + size * 0.3, 1.6, stroke=0, fill=1)
        elif vector == "square":
            self.c.setFillColor(color)
            self.c.rect(x, y + size * 0.15, 3.2, 3.2, stroke=0, fill=1)
        elif glyph:
            self.text(x, y, glyph, None, font, size, color)
        for index, line in enumerate(lines):
            self.text(x + indent, y - index * leading, line, label, font, size, color)
        return y - len(lines) * leading

    def rule(self, x0: float, x1: float, y: float, color: Color = black) -> None:
        self.c.setStrokeColor(color)
        self.c.setLineWidth(0.8)
        self.c.line(x0, y, x1, y)

    def new_page(self) -> None:
        self.c.showPage()
        self.page += 1

    def done(self, name: str, hints: dict | None = None) -> Sample:
        self.c.save()
        return Sample(name, self.buffer.getvalue(), self.truth, hints or {})


NAVY = HexColor("#1f3a5f")
TEAL = HexColor("#5aa3c8")
GREY = HexColor("#555555")
DARK = HexColor("#2b2d42")


def classic_formal() -> Sample:
    """Times, centred header, caps headings over rules, company — city."""
    p = Pen()
    y = H - 55
    p.text(W / 2 - 80, y, "JONATHAN M. REED", "name", "Times-Bold", 22)
    y -= 18
    p.pieces(
        120,
        y,
        [
            ("Boston, MA", "location"),
            ("(617) 555-0142", "phone"),
            ("jreed@gmail.com", "email"),
            ("linkedin.com/in/jreed", "link"),
        ],
        font="Times-Roman",
        size=10,
    )

    def heading(y: float, text: str, key: str) -> float:
        p.text(50, y, text, f"heading:{key}", "Times-Bold", 12)
        p.rule(50, W - 50, y - 4)
        return y - 18

    y = heading(y - 28, "PROFESSIONAL SUMMARY", "summary")
    for line in (
        "Finance operations leader with ten years of experience in audit, controls",
        "and process improvement across banking and insurance.",
    ):
        p.text(50, y, line, "text:summary", "Times-Roman", 10.5)
        y -= 13
    y = heading(y - 12, "PROFESSIONAL EXPERIENCE", "work_experience")
    roles = [
        (
            "Fidelity Investments — Boston, MA",
            "2019 – Present",
            "Senior Audit Manager",
            [
                [
                    "Led a team of eight auditors across three business units and",
                    "reduced repeat findings by 40% within two years.",
                ],
                [
                    "Designed the controls testing calendar used by the whole department."  # noqa: E501
                ],
            ],
        ),
        (
            "State Street Corporation — Quincy, MA",
            "2014 – 2019",
            "Internal Auditor",
            [
                ["Audited payments and custody processes for SOX compliance."],
                [
                    "Built Excel models that cut sample selection time from two days",
                    "to three hours.",
                ],
            ],
        ),
    ]
    for n, (company, dates, title, bullets) in enumerate(roles):
        p.text(50, y, company, f"entry:work_experience:{n}", "Times-Bold", 11)
        p.text(
            W - 50,
            y,
            dates,
            f"entry:work_experience:{n}",
            "Times-Roman",
            10.5,
            right=True,
        )
        y -= 14
        p.text(50, y, title, f"entry:work_experience:{n}", "Times-Italic", 10.5)
        y -= 14
        for b, lines in enumerate(bullets):
            y = p.bullet(
                58,
                y,
                lines,
                f"bullet:work_experience:{n}:{b}",
                font="Times-Roman",
                size=10.5,
            )
        y -= 8
    y = heading(y - 4, "EDUCATION", "education")
    p.text(50, y, "Boston University", "entry:education:0", "Times-Bold", 11)
    p.text(W - 50, y, "2014", "entry:education:0", "Times-Roman", 10.5, right=True)
    y -= 14
    p.text(
        50,
        y,
        "B.S. in Accounting, magna cum laude",
        "entry:education:0",
        "Times-Italic",
        10.5,
    )
    y -= 22
    y = heading(y, "SKILLS", "skills")
    p.text(50, y, "Audit:", "group", "Times-Bold", 10.5)
    p.pieces(
        82,
        y,
        [("SOX", "skill"), ("COSO", "skill"), ("Risk Assessment", "skill")],
        sep=", ",
        font="Times-Roman",
        size=10.5,
    )
    y -= 14
    p.text(50, y, "Tools:", "group", "Times-Bold", 10.5)
    p.pieces(
        82,
        y,
        [("Excel", "skill"), ("ACL", "skill"), ("SAP", "skill")],
        sep=", ",
        font="Times-Roman",
        size=10.5,
    )
    y -= 22
    y = heading(y, "AWARDS", "achievements")
    p.bullet(
        58,
        y,
        ["Fidelity Excellence Award, 2021"],
        "item:achievements:0",
        font="Times-Roman",
        size=10.5,
    )
    return p.done(
        "classic_formal",
        {
            "work_experience": [
                {"company": "Fidelity Investments", "title": "Senior Audit Manager"},
                {"company": "State Street Corporation", "title": "Internal Auditor"},
            ]
        },
    )


def modern_two_column() -> Sample:
    """Like Jobright's preview: wide left column, skills/education right."""
    p = Pen()
    y = H - 60
    p.text(50, y, "EMILY CARTER", "name", "Helvetica", 26)
    y -= 16
    p.text(50, y, "Data Scientist", "headline", "Helvetica", 8)
    y -= 13
    p.pieces(
        50,
        y,
        [
            ("San Francisco, CA", "location"),
            ("+1 4155550293", "phone"),
            ("emily.carter@outlook.com", "email"),
        ],
        sep="  |  ",
        size=8,
    )
    top = y - 26
    left, right = 50, 390

    def heading(x: float, y: float, text: str, key: str, width: float) -> float:
        p.text(x, y, text, f"heading:{key}", "Helvetica-Bold", 10, TEAL)
        p.rule(x, x + width, y - 3, GREY)
        return y - 14

    y = heading(left, top, "SUMMARY", "summary", 320)
    for line in (
        "Lead Data Scientist with experience developing data-driven solutions,",
        "including a real-time fraud detection model that reduced chargebacks",
        "by 31% and a recommendation engine that improved engagement by 18%.",
    ):
        p.text(left, y, line, "text:summary", size=8)
        y -= 10.5
    y = heading(left, y - 10, "LANGUAGES", "languages", 320)
    for n, lang in enumerate(("English(Native)", "French(Conversational)")):
        p.bullet(left, y, [lang], f"item:languages:{n}", size=8, indent=6, leading=10.5)
        y -= 10.5
    y = heading(left, y - 10, "WORK EXPERIENCE", "work_experience", 320)
    roles = [
        (
            "Stripe",
            "06/2020 - Present",
            "Lead Data Scientist",
            "San Francisco CA",
            [
                "Built a real-time fraud detection model that reduced chargebacks by 31%.",  # noqa: E501
                "Managed a team of 4 data scientists and 2 ML engineers.",
                "Deployed models to production using AWS SageMaker endpoints.",
            ],
        ),
        (
            None,
            "02/2018 - 05/2020",
            "Data Scientist",
            "Sunnyvale CA",
            [
                "Developed a recommendation engine that improved feed engagement by 18%.",  # noqa: E501
                "Built an A/B testing framework used across 5 product teams.",
            ],
        ),
        (
            "Nielsen",
            "08/2017 - 01/2018",
            "Junior Data Analyst",
            "New York NY",
            [
                "Produced weekly consumer behaviour reports for FMCG clients.",
                "Automated an Excel reporting pipeline, saving 12 hours per week.",
            ],
        ),
    ]
    for n, (company, dates, title, city, bullets) in enumerate(roles):
        label = f"entry:work_experience:{n}"
        if company:
            p.text(left, y, company, label, "Helvetica-Bold", 10)
            p.text(left + 320, y, dates, label, "Helvetica-Bold", 10, right=True)
        else:
            p.text(left, y, dates, label, "Helvetica-Bold", 10)
        y -= 12
        p.text(left, y, title, label, "Helvetica-Oblique", 9.5)
        p.text(left + 320, y, city, label, "Helvetica-Oblique", 9.5, right=True)
        y -= 11
        for b, text in enumerate(bullets):
            y = p.bullet(
                left,
                y,
                [text],
                f"bullet:work_experience:{n}:{b}",
                size=7.5,
                indent=6,
                leading=10,
            )
        y -= 6
    y = heading(left, y - 6, "CERTIFICATIONS", "certifications", 320)
    for n, cert in enumerate(
        ("Google Professional Data Engineer", "Deep Learning Specialisation (Coursera)")
    ):
        p.bullet(
            left, y, [cert], f"item:certifications:{n}", size=8, indent=6, leading=10.5
        )
        y -= 10.5
    y = heading(right, top, "SKILLS", "skills", 150)
    for skill in (
        "Python",
        "R",
        "TensorFlow",
        "PyTorch",
        "SQL",
        "Spark",
        "AWS SageMaker",
        "Pandas",
    ):
        p.bullet(right, y, [skill], "skill", size=8, indent=6, leading=10)
        y -= 10
    y = heading(right, y - 10, "EDUCATION", "education", 150)
    for n, (degree, year, school) in enumerate(
        (
            ("M.S., Data Science", "2017", "Stanford University"),
            ("B.S., Statistics", "2015", "UC Berkeley"),
        )
    ):
        label = f"entry:education:{n}"
        p.text(right, y, degree, label, "Helvetica-Bold", 10)
        y -= 12
        p.text(right, y, year, label, "Helvetica-Bold", 10)
        y -= 11
        p.text(right, y, school, label, "Helvetica-Oblique", 8.5)
        y -= 16
    return p.done(
        "modern_two_column",
        {
            "work_experience": [
                {"company": "Stripe", "title": "Lead Data Scientist"},
                {"company": "Stripe", "title": "Data Scientist"},
                {"company": "Nielsen", "title": "Junior Data Analyst"},
            ],
            "education": [
                {"institution": "Stanford University", "degree": "M.S., Data Science"},
                {"institution": "UC Berkeley", "degree": "B.S., Statistics"},
            ],
        },
    )


def graphical_sidebar() -> Sample:
    """Dark sidebar with a photo, icons and skill bars; timeline main column."""
    p = Pen()
    c = p.c
    c.setFillColor(DARK)
    c.rect(0, 0, 190, H, stroke=0, fill=1)
    c.setFillColor(HexColor("#8d99ae"))
    c.circle(95, H - 85, 45, stroke=0, fill=1)  # photo placeholder
    y = H - 160
    p.text(25, y, "PRIYA", "name", "Helvetica-Bold", 22, white)
    y -= 24
    p.text(25, y, "SHARMA", "name", "Helvetica-Bold", 22, white)
    y -= 18
    p.text(25, y, "UX Designer", "headline", "Helvetica", 11, HexColor("#edf2f4"))
    y -= 34

    def side_heading(y: float, text: str, key: str) -> float:
        p.text(25, y, text, f"heading:{key}", "Helvetica-Bold", 11, white)
        c.setStrokeColor(white)
        c.line(25, y - 4, 165, y - 4)
        return y - 20

    y = side_heading(y, "CONTACT", "contact")
    for icon, value, label in (
        ("(", "+91 98765 43210", "phone"),
        ("+", "priya.sharma@mail.com", "email"),
        ("H", "Bengaluru, India", "location"),
        ("4", "behance.net/priyas", "link"),
    ):
        p.text(25, y, icon, None, "ZapfDingbats", 8, white)
        p.text(38, y, value, label, "Helvetica", 8.5, white)
        y -= 15
    y = side_heading(y - 12, "SKILLS", "skills")
    for skill, level in (
        ("Figma", 0.9),
        ("User Research", 0.8),
        ("Prototyping", 0.85),
        ("HTML/CSS", 0.6),
    ):
        p.text(25, y, skill, "skill", "Helvetica", 9, white)
        c.setFillColor(HexColor("#8d99ae"))
        c.rect(25, y - 8, 140, 3, stroke=0, fill=1)
        c.setFillColor(white)
        c.rect(25, y - 8, 140 * level, 3, stroke=0, fill=1)
        y -= 24
    y = side_heading(y - 6, "LANGUAGES", "languages")
    for n, lang in enumerate(("English", "Hindi", "Kannada")):
        p.text(25, y, lang, f"item:languages:{n}", "Helvetica", 9, white)
        y -= 14
    x = 215
    y = H - 60
    p.text(x, y, "PROFILE", "heading:summary", "Helvetica-Bold", 13, DARK)
    y -= 18
    for line in (
        "Product designer with six years of experience shaping mobile banking",
        "and e-commerce apps, from research to polished interfaces.",
    ):
        p.text(x, y, line, "text:summary", "Helvetica", 9.5, GREY)
        y -= 13
    y -= 14
    p.text(x, y, "EXPERIENCE", "heading:work_experience", "Helvetica-Bold", 13, DARK)
    y -= 22
    c.setStrokeColor(HexColor("#8d99ae"))
    c.line(x + 3, y + 6, x + 3, y - 190)
    roles = [
        (
            "Senior UX Designer",
            "Razorpay  ·  2021 - Present",
            [
                ["Redesigned the merchant onboarding flow, raising completion by 22%."],
                [
                    "Ran 40+ usability sessions and turned findings into a shared",
                    "research library for six squads.",
                ],
            ],
        ),
        (
            "UX Designer",
            "Myntra  ·  2018 - 2021",
            [
                ["Designed the size-recommendation experience for the fashion app."],
                ["Built the first design system with 120 reusable components."],
            ],
        ),
    ]
    for n, (title, meta, bullets) in enumerate(roles):
        label = f"entry:work_experience:{n}"
        c.setFillColor(DARK)
        c.circle(x + 3, y + 3, 4, stroke=0, fill=1)  # timeline dot
        p.text(x + 16, y, title, label, "Helvetica-Bold", 11, DARK)
        y -= 14
        p.text(x + 16, y, meta, label, "Helvetica", 9, TEAL)
        y -= 15
        for b, lines in enumerate(bullets):
            y = (
                p.bullet(
                    x + 16,
                    y,
                    lines,
                    f"bullet:work_experience:{n}:{b}",
                    size=9.5,
                    color=GREY,
                    vector="square",
                    indent=9,
                )
                - 2
            )
        y -= 12
    p.text(x, y, "EDUCATION", "heading:education", "Helvetica-Bold", 13, DARK)
    y -= 20
    p.text(
        x,
        y,
        "B.Des, Interaction Design",
        "entry:education:0",
        "Helvetica-Bold",
        10.5,
        DARK,
    )
    y -= 14
    p.text(
        x, y, "NID Ahmedabad  ·  2014 - 2018", "entry:education:0", "Helvetica", 9, TEAL
    )
    return p.done(
        "graphical_sidebar",
        {
            "work_experience": [
                {"company": "Razorpay", "title": "Senior UX Designer"},
                {"company": "Myntra", "title": "UX Designer"},
            ]
        },
    )


def dense_multipage() -> Sample:
    """9pt, name left + contact right, one-line role headers, two pages."""
    p = Pen()
    y = H - 50
    p.text(40, y, "Arjun Mehta", "name", "Helvetica-Bold", 18)
    p.text(W - 40, y + 4, "arjun.mehta@proton.me", "email", size=8.5, right=True)
    p.text(W - 40, y - 7, "+91-9988776655", "phone", size=8.5, right=True)
    y -= 13
    p.text(
        40,
        y,
        "Backend Engineer · Distributed Systems",
        "headline",
        "Helvetica",
        9.5,
        GREY,
    )
    p.text(W - 40, y - 5, "github.com/arjunm", "link", size=8.5, right=True)
    y -= 26

    def heading(y: float, text: str, key: str) -> float:
        p.text(40, y, text, f"heading:{key}", "Helvetica-Bold", 10.5, NAVY)
        p.rule(40, W - 40, y - 3, NAVY)
        return y - 14

    y = heading(y, "Skills", "skills")
    p.pieces(
        40,
        y,
        [
            ("Go", "skill"),
            ("Java", "skill"),
            ("Kafka", "skill"),
            ("PostgreSQL", "skill"),
            ("Kubernetes", "skill"),
            ("gRPC", "skill"),
            ("Redis", "skill"),
        ],
        sep=" | ",
        size=9,
    )
    y = heading(y - 18, "Experience", "work_experience")
    roles = [
        ("Flipkart | Senior Software Engineer | Jan 2021 – Present", 9),
        ("Swiggy | Software Engineer | Jul 2018 – Dec 2020", 7),
        ("Infosys | Systems Engineer | Jun 2016 – Jun 2018", 5),
    ]
    for n, (header, count) in enumerate(roles):
        if y < 120:
            p.text(W / 2 - 10, 30, "1 / 2", None, size=8, color=GREY)
            p.new_page()
            y = H - 50
        p.text(40, y, header, f"entry:work_experience:{n}", "Helvetica-Bold", 9.5)
        y -= 12
        for b in range(count):
            if y < 60:
                p.text(W / 2 - 10, 30, "1 / 2", None, size=8, color=GREY)
                p.new_page()
                y = H - 50
            lines = [
                f"- Scaled service {n}.{b} to handle peak sale traffic with sharded queues"  # noqa: E501
            ]
            if b % 3 == 0:
                lines = [
                    f"- Owned the order pipeline {n}.{b} and cut p99 latency from 900ms to",  # noqa: E501
                    "  220ms by moving hot paths to an in-memory cache.",
                ]
            for index, line in enumerate(lines):
                p.text(
                    48, y - index * 11, line, f"bullet:work_experience:{n}:{b}", size=9
                )
            y -= 11 * len(lines)
        y -= 8
    y = heading(y - 4, "Education", "education")
    p.text(
        40,
        y,
        "IIT Roorkee | B.Tech, Computer Science | 2012 – 2016",
        "entry:education:0",
        "Helvetica-Bold",
        9.5,
    )
    p.text(W / 2 - 10, 30, "2 / 2", None, size=8, color=GREY)
    return p.done(
        "dense_multipage",
        {
            "work_experience": [
                {"company": "Flipkart", "title": "Senior Software Engineer"},
                {"company": "Swiggy", "title": "Software Engineer"},
                {"company": "Infosys", "title": "Systems Engineer"},
            ]
        },
    )


def fresher() -> Sample:
    """Stacked contact lines, education first, projects, categories."""
    p = Pen()
    y = H - 55
    p.text(50, y, "Sneha Iyer", "name", "Helvetica-Bold", 20)
    y -= 16
    for value, label in (
        ("Email: sneha.iyer@college.edu", "email"),
        ("Phone: +91 91234 56789", "phone"),
        ("LinkedIn: linkedin.com/in/snehaiyer", "link"),
        ("Chennai, Tamil Nadu", "location"),
    ):
        p.text(50, y, value, label, size=9.5)
        y -= 12

    def heading(y: float, text: str, key: str) -> float:
        p.text(50, y, text, f"heading:{key}", "Helvetica-Bold", 11)
        p.rule(50, W - 50, y - 3)
        return y - 15

    y = heading(y - 14, "CAREER OBJECTIVE", "summary")
    p.text(
        50,
        y,
        "Final-year student seeking a data analyst role to apply SQL and Python.",
        "text:summary",
        size=9.5,
    )
    y = heading(y - 22, "EDUCATION", "education")
    for n, (school, degree, meta) in enumerate(
        (
            ("Anna University", "B.E. Computer Science", "CGPA 8.7 / 10   2021 – 2025"),
            ("DAV Higher Secondary School", "Class XII (CBSE)", "94%   2021"),
        )
    ):
        label = f"entry:education:{n}"
        p.text(50, y, school, label, "Helvetica-Bold", 10)
        y -= 12
        p.text(50, y, degree, label, "Helvetica-Oblique", 9.5)
        p.text(W - 50, y, meta, label, size=9.5, right=True)
        y -= 18
    y = heading(y, "ACADEMIC PROJECTS", "projects")
    for n, (name, bullets) in enumerate(
        (
            (
                "Movie Recommendation System",
                [
                    "Built a collaborative-filtering model in Python on 1M ratings.",
                    "Served results through a Flask API.",
                ],
            ),
            (
                "Sales Dashboard",
                ["Designed a Power BI dashboard for a local retailer."],
            ),
        )
    ):
        p.text(50, y, name, f"entry:projects:{n}", "Helvetica-Bold", 10)
        y -= 12
        for b, text in enumerate(bullets):
            y = p.bullet(
                58, y, [text], f"bullet:projects:{n}:{b}", size=9.5, leading=12
            )
        y -= 6
    y = heading(y - 4, "TECHNICAL SKILLS", "skills")
    for group, skills in (
        ("Languages:", ["Python", "SQL", "C++"]),
        ("Tools:", ["Power BI", "Excel", "Git"]),
    ):
        p.text(50, y, group, "group", "Helvetica-Bold", 9.5)
        p.pieces(110, y, [(s, "skill") for s in skills], sep=", ", size=9.5)
        y -= 12
    y = heading(y - 10, "ACHIEVEMENTS", "achievements")
    for n, text in enumerate(
        ("Winner, Smart India Hackathon 2023", "Top 5% in NPTEL Data Science")
    ):
        p.bullet(58, y, [text], f"item:achievements:{n}", size=9.5, leading=12)
        y -= 12
    y = heading(y - 10, "INTERESTS", "interests")
    p.text(50, y, "Chess, carnatic music, trekking", "item:interests:0", size=9.5)
    return p.done(
        "fresher",
        {
            "education": [
                {"institution": "Anna University"},
                {"institution": "DAV Higher Secondary School"},
            ]
        },
    )


def timeline_gutter() -> Sample:
    """Dates in a left gutter on the same baseline as the role title."""
    p = Pen()
    y = H - 55
    p.text(50, y, "Daniel Okafor", "name", "Helvetica-Bold", 20)
    y -= 15
    p.pieces(
        50,
        y,
        [
            ("Lagos, Nigeria", "location"),
            ("daniel.okafor@gmail.com", "email"),
            ("+234 803 555 0199", "phone"),
        ],
        sep="   ",
        size=9,
    )
    y -= 30
    p.text(50, y, "Experience", "heading:work_experience", "Helvetica-Bold", 13)
    y -= 20
    for n, (dates, title, company, bullets) in enumerate(
        (
            (
                "2020 – Now",
                "Product Manager",
                "Paystack",
                [
                    "Launched recurring payments for 30k merchants.",
                    "Set the quarterly roadmap with engineering.",
                ],
            ),
            (
                "2017 – 2020",
                "Business Analyst",
                "Andela",
                ["Analysed developer placement data in SQL."],
            ),
        )
    ):
        label = f"entry:work_experience:{n}"
        p.text(50, y, dates, label, size=9, color=GREY)
        p.text(150, y, title, label, "Helvetica-Bold", 10.5)
        y -= 13
        p.text(150, y, company, label, "Helvetica-Oblique", 9.5)
        y -= 13
        for b, text in enumerate(bullets):
            y = p.bullet(
                150, y, [text], f"bullet:work_experience:{n}:{b}", size=9.5, leading=12
            )
        y -= 10
    p.text(50, y, "Education", "heading:education", "Helvetica-Bold", 13)
    y -= 20
    p.text(50, y, "2013 – 2017", "entry:education:0", size=9, color=GREY)
    p.text(
        150,
        y,
        "B.Sc. Economics, University of Lagos",
        "entry:education:0",
        "Helvetica-Bold",
        10.5,
    )
    return p.done(
        "timeline_gutter",
        {
            "work_experience": [
                {"company": "Paystack", "title": "Product Manager"},
                {"company": "Andela", "title": "Business Analyst"},
            ]
        },
    )


def paragraphs_no_bullets() -> Sample:
    """Roles described in paragraphs; company and dates in body style."""
    p = Pen()
    y = H - 55
    p.text(50, y, "Maria Gonzalez", "name", "Times-Bold", 20)
    y -= 15
    p.text(50, y, "maria.gonzalez@yahoo.com  ·  Madrid, Spain", None, "Times-Roman", 10)
    p.truth.append(Truth("maria.gonzalez@yahoo.com", "email", 0, H - y, 50))
    p.truth.append(Truth("Madrid, Spain", "location", 0, H - y, 50))
    y -= 30
    p.text(50, y, "WORK EXPERIENCE", "heading:work_experience", "Times-Bold", 12)
    y -= 18
    for n, (title, meta, para) in enumerate(
        (
            (
                "Marketing Manager",
                "Zara, Madrid   March 2019 – Present",
                [
                    "Led brand campaigns for three seasonal collections and managed a",
                    "budget of two million euros across digital and print channels.",
                ],
            ),
            (
                "Marketing Specialist",
                "Mango, Barcelona   June 2016 – February 2019",
                [
                    "Planned social media calendars and grew the Instagram audience",
                    "from 200k to 1.1M followers.",
                ],
            ),
        )
    ):
        label = f"entry:work_experience:{n}"
        p.text(50, y, title, label, "Times-Bold", 11)
        y -= 13
        p.text(50, y, meta, label, "Times-Roman", 10.5)
        y -= 13
        for line in para:
            p.text(50, y, line, f"body:work_experience:{n}", "Times-Roman", 10.5)
            y -= 13
        y -= 10
    p.text(50, y, "EDUCATION", "heading:education", "Times-Bold", 12)
    y -= 18
    p.text(50, y, "MBA, IE Business School", "entry:education:0", "Times-Bold", 11)
    y -= 13
    p.text(
        50, y, "September 2014 – June 2016", "entry:education:0", "Times-Roman", 10.5
    )
    return p.done(
        "paragraphs_no_bullets",
        {
            "work_experience": [
                {"company": "Zara", "title": "Marketing Manager"},
                {"company": "Mango", "title": "Marketing Specialist"},
            ]
        },
    )


def skills_grid_banners() -> Sample:
    """Headings on coloured banners, a skills grid, name left / contact right."""
    p = Pen()
    c = p.c
    y = H - 55
    p.text(50, y, "Kenji Watanabe", "name", "Helvetica-Bold", 22, NAVY)
    p.text(W - 50, y + 6, "Tokyo, Japan", "location", size=9, right=True)
    p.text(W - 50, y - 6, "kenji.w@icloud.com", "email", size=9, right=True)
    y -= 20
    p.text(50, y, "Mechanical Engineer", "headline", "Helvetica-Oblique", 11)
    y -= 30

    def banner(y: float, text: str, key: str) -> float:
        c.setFillColor(NAVY)
        c.rect(45, y - 5, W - 90, 17, stroke=0, fill=1)
        p.text(52, y, text, f"heading:{key}", "Helvetica-Bold", 10.5, white)
        return y - 22

    y = banner(y, "Core Competencies", "skills")
    grid = [("SolidWorks", "ANSYS", "GD&T"), ("FMEA", "Lean Six Sigma", "MATLAB")]
    for row in grid:
        for col, skill in enumerate(row):
            p.text(55 + col * 160, y, skill, "skill", size=9.5)
        y -= 13
    y = banner(y - 8, "Professional Experience", "work_experience")
    p.text(
        50,
        y,
        "Toyota Motor Corporation",
        "entry:work_experience:0",
        "Helvetica-Bold",
        10.5,
    )
    p.text(
        W - 50, y, "Apr 2018 – Present", "entry:work_experience:0", size=9.5, right=True
    )
    y -= 13
    p.text(
        50,
        y,
        "Design Engineer, Powertrain",
        "entry:work_experience:0",
        "Helvetica-Oblique",
        10,
    )
    y -= 13
    for b, text in enumerate(
        (
            "Cut bracket weight by 18% using topology optimisation.",
            "Led DFMEA reviews for the hybrid gearbox programme.",
        )
    ):
        y = p.bullet(
            56,
            y,
            [text],
            f"bullet:work_experience:0:{b}",
            glyph="",
            vector="circle",
            size=9.5,
        )
    y = banner(y - 10, "Volunteer Experience", "volunteering")
    p.text(
        50,
        y,
        "Engineers Without Borders Japan",
        "entry:volunteering:0",
        "Helvetica-Bold",
        10.5,
    )
    p.text(W - 50, y, "2019 – 2022", "entry:volunteering:0", size=9.5, right=True)
    y -= 13
    y = p.bullet(
        56,
        y,
        ["Designed low-cost water pumps for rural schools."],
        "bullet:volunteering:0:0",
        glyph="",
        vector="circle",
        size=9.5,
    )
    y = banner(y - 10, "Publications", "publications")
    p.text(
        50,
        y,
        "Watanabe K. (2021). Lightweight brackets for EV drivetrains. JSAE Review.",
        "item:publications:0",
        size=9.5,
    )
    return p.done(
        "skills_grid_banners",
        {
            "work_experience": [
                {
                    "company": "Toyota Motor Corporation",
                    "title": "Design Engineer, Powertrain",
                }
            ]
        },
    )


def unknown_headings() -> Sample:
    """Sections the editor never heard of, styled like the known ones."""
    p = Pen()
    y = H - 55
    p.text(50, y, "Lena Fischer", "name", "Helvetica-Bold", 20)
    y -= 15
    p.pieces(
        50,
        y,
        [("lena.fischer@web.de", "email"), ("Berlin, Germany", "location")],
        size=9.5,
    )
    y -= 30

    def heading(y: float, text: str, key: str) -> float:
        p.text(50, y, text, f"heading:{key}", "Helvetica-Bold", 11.5, NAVY)
        return y - 16

    y = heading(y, "Experience", "work_experience")
    p.text(
        50,
        y,
        "Siemens AG — Data Engineer",
        "entry:work_experience:0",
        "Helvetica-Bold",
        10,
    )
    p.text(W - 50, y, "2019 – 2024", "entry:work_experience:0", size=9.5, right=True)
    y -= 13
    y = p.bullet(
        56,
        y,
        ["Migrated 40 ETL jobs to Airflow."],
        "bullet:work_experience:0:0",
        size=9.5,
    )
    y = heading(y - 10, "Leadership", "activities")
    y = p.bullet(
        56, y, ["Captain, university rowing team"], "item:activities:0", size=9.5
    )
    y = heading(y - 10, "Hobbies", "interests")
    p.text(50, y, "Rowing, photography", "item:interests:0", size=9.5)
    y -= 26
    y = heading(y, "Open Source", "other")
    y = p.bullet(
        56,
        y,
        ["Maintainer of a pandas plugin for parquet schemas"],
        "item:other:0",
        size=9.5,
    )
    y = heading(y - 10, "Education", "education")
    p.text(
        50,
        y,
        "TU Munich — M.Sc. Informatics",
        "entry:education:0",
        "Helvetica-Bold",
        10,
    )
    return p.done(
        "unknown_headings",
        {"work_experience": [{"company": "Siemens AG", "title": "Data Engineer"}]},
    )


PDF_SAMPLES: list[Callable[[], Sample]] = [
    classic_formal,
    modern_two_column,
    graphical_sidebar,
    dense_multipage,
    fresher,
    timeline_gutter,
    paragraphs_no_bullets,
    skills_grid_banners,
    unknown_headings,
]


# -- batch 2: written to break the map, before tuning it ---------------------------


def light_left_sidebar() -> Sample:
    """Full-width name, then a grey left sidebar and the main column right."""
    p = Pen()
    c = p.c
    y = H - 55
    p.text(50, y, "Thomas Becker", "name", "Helvetica-Bold", 24, NAVY)
    y -= 18
    p.pieces(
        50,
        y,
        [
            ("thomas.becker@gmail.com", "email"),
            ("+49 151 2345 6789", "phone"),
            ("https://tbecker.dev", "link"),
        ],
        sep="  •  ",
        size=9,
    )
    top = y - 30
    c.setFillColor(HexColor("#eef1f5"))
    c.rect(40, 40, 160, top - 30, stroke=0, fill=1)
    y = top
    p.text(50, y, "SKILLS", "heading:skills", "Helvetica-Bold", 10.5, NAVY)
    y -= 15
    for skill in ("Kotlin", "Swift", "Firebase", "CI/CD"):
        p.text(50, y, skill, "skill", size=9)
        y -= 12
    y -= 10
    p.text(50, y, "EDUCATION", "heading:education", "Helvetica-Bold", 10.5, NAVY)
    y -= 15
    p.text(50, y, "B.Sc. Informatics", "entry:education:0", "Helvetica-Bold", 9)
    y -= 11
    p.text(50, y, "KIT Karlsruhe", "entry:education:0", size=9)
    y -= 11
    p.text(50, y, "2012 – 2016", "entry:education:0", size=9)
    y -= 20
    p.text(50, y, "LANGUAGES", "heading:languages", "Helvetica-Bold", 10.5, NAVY)
    y -= 15
    for n, lang in enumerate(("German (native)", "English (C1)")):
        p.text(50, y, lang, f"item:languages:{n}", size=9)
        y -= 12
    x, y = 225, top
    p.text(x, y, "EXPERIENCE", "heading:work_experience", "Helvetica-Bold", 10.5, NAVY)
    y -= 16
    for n, (title, company, dates, bullets) in enumerate(
        (
            (
                "Senior Mobile Engineer",
                "N26",
                "2020 – present",
                [
                    ["Rebuilt the card screen in Jetpack Compose for 8M users."],
                    [
                        "Cut crash rate from 1.2% to 0.3% with staged rollouts and",
                        "automated crash triage.",
                    ],
                ],
            ),
            (
                "Mobile Engineer",
                "Delivery Hero",
                "2016 – 2020",
                [
                    ["Shipped the rider app's offline mode."],
                ],
            ),
        )
    ):
        label = f"entry:work_experience:{n}"
        p.text(x, y, title, label, "Helvetica-Bold", 10)
        p.text(W - 45, y, dates, label, size=9, right=True)
        y -= 12
        p.text(x, y, company, label, "Helvetica-Oblique", 9.5, GREY)
        y -= 13
        for b, lines in enumerate(bullets):
            y = p.bullet(
                x + 4, y, lines, f"bullet:work_experience:{n}:{b}", size=9, leading=11.5
            )
        y -= 10
    return p.done(
        "light_left_sidebar",
        {
            "work_experience": [
                {"company": "N26", "title": "Senior Mobile Engineer"},
                {"company": "Delivery Hero", "title": "Mobile Engineer"},
            ]
        },
    )


def table_skills_flush_wrap() -> Sample:
    """Skills as a label column, wraps without hanging indent, "at" titles."""
    p = Pen()
    y = H - 55
    p.text(50, y, "Aisha Khan", "name", "Helvetica-Bold", 20)
    y -= 15
    p.pieces(
        50,
        y,
        [("Dubai, UAE", "location"), ("aisha.khan@outlook.com", "email")],
        size=9.5,
    )
    y -= 28

    def heading(y: float, text: str, key: str) -> float:
        p.text(50, y, text, f"heading:{key}", "Helvetica-Bold", 11)
        p.rule(50, W - 50, y - 3)
        return y - 15

    y = heading(y, "SUMMARY", "summary")
    for b, text in enumerate(
        (
            "Cloud architect with 9 years on AWS and Azure.",
            "Certified Kubernetes administrator.",
        )
    ):
        y = p.bullet(56, y, [text], f"item:summary:{b}", size=9.5, leading=12)
    y = heading(y - 10, "SKILLS", "skills")
    for group, values in (
        ("Cloud", ["AWS", "Azure", "GCP"]),
        ("Infra as code", ["Terraform", "Pulumi"]),
    ):
        p.text(50, y, group, "group", "Helvetica-Bold", 9.5)
        p.pieces(150, y, [(v, "skill") for v in values], sep=", ", size=9.5)
        y -= 12
    y = heading(y - 10, "EXPERIENCE", "work_experience")
    p.text(
        50,
        y,
        "Solutions Architect at Careem (2019 – 2024)",
        "entry:work_experience:0",
        "Helvetica-Bold",
        10,
    )
    y -= 13
    for b, lines in enumerate(
        (
            [
                "• Designed a multi-region active-active setup that kept the ride",
                "booking API up during two regional outages.",
            ],
            ["• Moved 300 services to Terraform modules."],
        )
    ):
        for index, line in enumerate(lines):
            p.text(56, y - index * 12, line, f"bullet:work_experience:0:{b}", size=9.5)
        y -= 12 * len(lines)
    y -= 8
    p.text(
        50, y, "Amazon Web Services", "entry:work_experience:1", "Helvetica-Bold", 10
    )
    y -= 13
    for r, (title, dates, bullet) in enumerate(
        (
            (
                "Cloud Support Engineer II",
                "2017 – 2019",
                "Led escalations for enterprise EC2 customers.",
            ),
            (
                "Cloud Support Engineer",
                "2015 – 2017",
                "Resolved 1,200+ networking cases.",
            ),
        )
    ):
        n = 1 + r
        p.text(50, y, title, f"entry:work_experience:{n}", "Helvetica-Oblique", 9.5)
        p.text(W - 50, y, dates, f"entry:work_experience:{n}", size=9.5, right=True)
        y -= 12
        y = p.bullet(
            56, y, [bullet], f"bullet:work_experience:{n}:0", size=9.5, leading=12
        )
        y -= 4
    y = heading(y - 8, "EDUCATION", "education")
    p.text(
        50,
        y,
        "B.E. Electronics, Manipal University",
        "entry:education:0",
        "Helvetica-Bold",
        10,
    )
    y -= 12
    for b, text in enumerate(("Coursework: Networks, Operating Systems",)):
        y = p.bullet(56, y, [text], f"bullet:education:0:{b}", size=9.5, leading=12)
    return p.done(
        "table_skills_flush_wrap",
        {
            "work_experience": [
                {"company": "Careem", "title": "Solutions Architect"},
                {
                    "company": "Amazon Web Services",
                    "title": "Cloud Support Engineer II",
                },
                {"company": "Amazon Web Services", "title": "Cloud Support Engineer"},
            ]
        },
    )


def running_header_two_pages() -> Sample:
    """Page 2 repeats the name at the top; a role continues across pages."""
    p = Pen()
    y = H - 55
    p.text(W / 2 - 60, y, "OLIVIA BROWN", "name", "Helvetica-Bold", 18)
    y -= 15
    p.pieces(
        150,
        y,
        [("olivia.brown@me.com", "email"), ("(212) 555-0187", "phone")],
        sep="  •  ",
        size=9,
    )
    y -= 12
    p.pieces(
        170,
        y,
        [("New York, NY", "location"), ("linkedin.com/in/oliviabrown", "link")],
        sep="  •  ",
        size=9,
    )
    y -= 28
    p.text(50, y, "EXPERIENCE", "heading:work_experience", "Helvetica-Bold", 11)
    p.rule(50, W - 50, y - 3)
    y -= 16
    n = 0
    for n, (company, count) in enumerate(
        (("Goldman Sachs", 22), ("JPMorgan Chase", 4))
    ):
        p.text(50, y, company, f"entry:work_experience:{n}", "Helvetica-Bold", 10)
        p.text(
            W - 50,
            y,
            "2015 – 2024" if n == 0 else "2011 – 2015",
            f"entry:work_experience:{n}",
            size=9.5,
            right=True,
        )
        y -= 12
        p.text(
            50,
            y,
            "Vice President, Equity Research" if n == 0 else "Analyst",
            f"entry:work_experience:{n}",
            "Helvetica-Oblique",
            9.5,
        )
        y -= 13
        for b in range(count):
            if y < 70:
                p.text(W - 70, 35, "Page 1", None, size=8, color=GREY)
                p.new_page()
                y = H - 40
                p.text(50, y, "Olivia Brown — Page 2", None, "Helvetica-Bold", 9, GREY)
                y -= 24
            y = p.bullet(
                56,
                y,
                [
                    f"Covered sector {b} and published {b + 3} initiation reports for clients."  # noqa: E501
                ],
                f"bullet:work_experience:{n}:{b}",
                size=9.5,
                leading=12.5,
            )
        y -= 10
    p.text(50, y, "EDUCATION", "heading:education", "Helvetica-Bold", 11)
    p.rule(50, W - 50, y - 3)
    y -= 16
    p.text(
        50,
        y,
        "Columbia University — B.A. Economics",
        "entry:education:0",
        "Helvetica-Bold",
        10,
    )
    return p.done(
        "running_header_two_pages",
        {
            "work_experience": [
                {
                    "company": "Goldman Sachs",
                    "title": "Vice President, Equity Research",
                },
                {"company": "JPMorgan Chase", "title": "Analyst"},
            ]
        },
    )


def scanned_image_only() -> Sample:
    """A scanned resume: one image, no text layer. The map must be empty."""
    image = fitz.open()
    page = image.new_page(width=W, height=H)
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 200, 260), False)
    pix.clear_with(230)
    page.insert_image(fitz.Rect(50, 50, W - 50, H - 50), pixmap=pix)
    return Sample("scanned_image_only", image.tobytes(), [])


PDF_SAMPLES += [
    light_left_sidebar,
    table_skills_flush_wrap,
    running_header_two_pages,
    scanned_image_only,
]


# -- batch 3: graphical styles --------------------------------------------------------


def canva_band() -> Sample:
    """Name on a coloured band, icon headings, pills, rating dots, 2 pages."""
    p = Pen()
    c = p.c
    c.setFillColor(HexColor("#264653"))
    c.rect(0, H - 110, W, 110, stroke=0, fill=1)
    p.pieces(
        40,
        H - 60,
        [("RAHUL VERMA", "name"), ("Data Engineer", "headline")],
        sep="  |  ",
        font="Helvetica-Bold",
        size=22,
        color=white,
    )
    p.text(40, H - 85, "rahul.verma@gmail.com", "email", size=9, color=white)
    p.text(220, H - 85, "+91 99887 66554", "phone", size=9, color=white)
    p.text(360, H - 85, "Pune, India", "location", size=9, color=white)
    left, right = 40, 380

    def heading(x: float, y: float, icon: str, text: str, key: str) -> float:
        p.text(x, y, icon, None, "ZapfDingbats", 11, HexColor("#e76f51"))
        p.text(
            x + 16, y, text, f"heading:{key}", "Helvetica-Bold", 11, HexColor("#264653")
        )
        return y - 18

    y = heading(left, H - 140, "F", "E X P E R I E N C E", "work_experience")
    for n, (title, meta, bullets) in enumerate(
        (
            (
                "Senior Data Engineer",
                "Zomato  |  2021 – Present",
                [
                    "Built streaming pipelines on Kafka and Flink for 2B events a day.",
                    "Cut warehouse cost by 35% with partition pruning.",
                ],
            ),
            (
                "Data Engineer",
                "TCS  |  2018 – 2021",
                ["Migrated on-prem Hadoop jobs to AWS EMR."],
            ),
        )
    ):
        label = f"entry:work_experience:{n}"
        p.text(left, y, title, label, "Helvetica-Bold", 10.5)
        y -= 13
        p.text(left, y, meta, label, "Helvetica", 9, HexColor("#2a9d8f"))
        y -= 14
        for b, text in enumerate(bullets):
            y = p.bullet(
                left + 4,
                y,
                [text],
                f"bullet:work_experience:{n}:{b}",
                size=9,
                leading=12,
            )
        y -= 10
    y = heading(right, H - 140, "n", "SKILLS", "skills")
    rows = (("Spark", "Kafka"), ("Airflow", "dbt"), ("Snowflake",))
    for row in rows:
        x = right
        for skill in row:
            width = c.stringWidth(skill, "Helvetica", 9) + 14
            c.setFillColor(HexColor("#e9f5f3"))
            c.roundRect(x, y - 4, width, 15, 6, stroke=0, fill=1)
            p.text(x + 7, y, skill, "skill", size=9)
            x += width + 8
        y -= 22
    y = heading(right, y - 6, "l", "LANGUAGES", "languages")
    for n, (lang, dots) in enumerate((("English", 5), ("Hindi", 5), ("Marathi", 3))):
        p.text(right, y, lang, f"item:languages:{n}", size=9)
        p.text(right + 80, y, "l" * dots, None, "ZapfDingbats", 7, HexColor("#2a9d8f"))
        y -= 14
    p.new_page()
    y = H - 60
    y = heading(left, y, "4", "EDUCATION", "education")
    p.text(
        left,
        y,
        "B.Tech, Information Technology",
        "entry:education:0",
        "Helvetica-Bold",
        10.5,
    )
    p.text(W - 40, y, "2014 – 2018", "entry:education:0", size=9, right=True)
    y -= 13
    p.text(
        left,
        y,
        "College of Engineering, Pune",
        "entry:education:0",
        "Helvetica-Oblique",
        9.5,
    )
    y -= 26
    y = heading(left, y, "H", "CERTIFICATIONS", "certifications")
    for n, cert in enumerate(
        ("AWS Certified Data Analytics – Specialty", "Databricks Certified Associate")
    ):
        y = p.bullet(
            left + 4, y, [cert], f"item:certifications:{n}", size=9.5, leading=13
        )
    return p.done(
        "canva_band",
        {
            "work_experience": [
                {"company": "Zomato", "title": "Senior Data Engineer"},
                {"company": "TCS", "title": "Data Engineer"},
            ]
        },
    )


PDF_SAMPLES += [canva_band]


def real_world_quirks() -> Sample:
    """Cases met in real uploads: "●" glyphs set as their own tiny lines,
    "Roles and Responsibilities:" labels, a date row in the company's style,
    a title-case company in the headings' font, flush-wrapped labelled skills
    with brackets, and a "B.S." degree above its school and years."""
    p = Pen()
    y = H - 55
    p.text(50, y, "PRIYA NAIR", "name", "Helvetica-Bold", 20)
    y -= 16
    p.pieces(
        50,
        y,
        [
            ("Kochi, Kerala", "location"),
            ("priya.nair@mail.com", "email"),
            ("+91 99887 66554", "phone"),
            ("priya-nair.netlify.app", "link"),
        ],
        size=9.5,
    )
    y -= 24

    def heading(y: float, text: str, key: str) -> float:
        p.text(50, y, text, f"heading:{key}", "Helvetica-Bold", 11)
        p.rule(50, W - 50, y - 3)
        return y - 16

    def glyph_bullet(y: float, lines: list[str], label: str) -> float:
        # The glyph is a line of its own: tiny, its baseline 3pt higher.
        p.text(58, y + 3, "\u2022", None, "Helvetica", 5)
        for index, line in enumerate(lines):
            p.text(70, y - index * 13, line, label, size=10)
        return y - len(lines) * 13 - 3

    y = heading(y, "WORK EXPERIENCE", "work_experience")
    p.text(50, y, "Acme Pay", "entry:work_experience:0", "Helvetica-Bold", 10)
    y -= 13
    p.text(50, y, "Backend Engineer", "entry:work_experience:0", "Helvetica-Bold", 10)
    y -= 13
    p.text(
        50,
        y,
        "Jan 2021 \u2013 Present",
        "entry:work_experience:0",
        "Helvetica-Bold",
        10,
    )
    y -= 15
    p.text(50, y, "Roles and Responsibilities:", "body:work_experience:0", size=10)
    y -= 15
    y = glyph_bullet(
        y,
        [
            "Built the payments ledger in Python and PostgreSQL for 2M daily",
            "transactions across four regions.",
        ],
        "bullet:work_experience:0:0",
    )
    y = glyph_bullet(
        y, ["Cut API latency by 40% with Redis caching."], "bullet:work_experience:0:1"
    )
    y -= 6
    p.text(50, y, "Freelance", "entry:work_experience:1", "Helvetica-Bold", 11)
    y -= 13
    p.text(50, y, "N8N Workflow Developer", "entry:work_experience:1", size=10)
    p.text(
        W - 50,
        y,
        "Oct 2019 \u2013 Dec 2020",
        "entry:work_experience:1",
        size=10,
        right=True,
    )
    y -= 15
    y = glyph_bullet(
        y,
        ["Automated renewal reminders for two insurance clients."],
        "bullet:work_experience:1:0",
    )
    y = heading(y - 8, "TECHNICAL SKILLS", "skills")
    for group, first, wrap in (
        (
            "AI & LLM:",
            ["Large Language Models (LLMs)", "OpenAI"],
            ["API", "Gemini API"],
        ),
        (
            "Working Knowledge:",
            ["Python", "AWS (EC2, S3, IAM)", "Basic REST API"],
            ["development", "FastAPI"],
        ),
    ):
        end = p.text(50, y, group, "group", size=9.5)
        p.pieces(end + 3, y, [(s, "skill") for s in first], sep=", ", size=9.5)
        y -= 11.5  # a flush wrap, tight under its line
        p.pieces(50, y, [(s, "skill") for s in wrap], sep=", ", size=9.5)
        y -= 14
    y = heading(y - 6, "EDUCATION", "education")
    p.text(50, y, "B.S., Computer Science", "entry:education:0", "Helvetica-Bold", 10)
    y -= 13
    p.text(50, y, "State University", "entry:education:0", size=10)
    y -= 13
    p.text(50, y, "2015 \u2013 2019", "entry:education:0", size=10)
    return p.done("real_world_quirks")


PDF_SAMPLES += [real_world_quirks]


# -- Word files ------------------------------------------------------------------------


@dataclass
class DocxSample:
    name: str
    data: bytes
    truth: list[tuple[str, str]]  # (text, label) in reading order
    hints: dict = field(default_factory=dict)


class Writer:
    """A python-docx document that records the true label of each piece."""

    def __init__(self) -> None:
        from docx import Document

        self.doc = Document()
        self.truth: list[tuple[str, str]] = []

    def para(
        self,
        text: str,
        label: str | None = None,
        *,
        style: str | None = None,
        bold: bool = False,
        italic: bool = False,
        size: float | None = None,
        pieces: list[tuple[str, str]] | None = None,
        target=None,
    ):
        from docx.shared import Pt

        owner = target if target is not None else self.doc
        paragraph = owner.add_paragraph(style=style) if style else owner.add_paragraph()
        run = paragraph.add_run(text)
        run.bold, run.italic = bold or None, italic or None
        if size:
            run.font.size = Pt(size)
        if pieces:
            self.truth.extend(pieces)
        elif label:
            self.truth.append(
                (
                    text.lstrip("• ").split("\t")[0].strip()
                    if label.startswith("bullet")
                    else text.strip(),
                    label,
                )
            )
        return paragraph

    def done(self, name: str, hints: dict | None = None) -> DocxSample:
        buffer = io.BytesIO()
        self.doc.save(buffer)
        return DocxSample(name, buffer.getvalue(), self.truth, hints or {})


def docx_word_styles() -> DocxSample:
    w = Writer()
    w.para("Ananya Rao", "name", style="Title")
    w.para(
        "Hyderabad, India | ananya.rao@gmail.com | +91 90000 12345",
        pieces=[
            ("Hyderabad, India", "location"),
            ("ananya.rao@gmail.com", "email"),
            ("+91 90000 12345", "phone"),
        ],
    )
    w.para("Summary", "heading:summary", style="Heading 1")
    w.para("QA engineer with five years of test automation in fintech.", "text:summary")
    w.para("Experience", "heading:work_experience", style="Heading 1")
    for n, (company, dates, title, bullets) in enumerate(
        (
            (
                "PhonePe",
                "2021 – Present",
                "Senior QA Engineer",
                [
                    "Built a Playwright suite of 900 tests.",
                    "Cut release regression time from 3 days to 4 hours.",
                ],
            ),
            (
                "Wipro",
                "2019 – 2021",
                "QA Engineer",
                ["Wrote API tests in Postman and REST Assured."],
            ),
        )
    ):
        w.para(
            f"{company}\t\t{dates}",
            bold=True,
            pieces=[
                (company, f"entry:work_experience:{n}"),
                (dates, f"entry:work_experience:{n}"),
            ],
        )
        w.para(title, f"entry:work_experience:{n}", italic=True)
        for b, text in enumerate(bullets):
            w.para(text, f"bullet:work_experience:{n}:{b}", style="List Bullet")
    w.para("Skills", "heading:skills", style="Heading 1")
    w.para(
        "Selenium, Playwright, Java, Jenkins",
        pieces=[(s, "skill") for s in ("Selenium", "Playwright", "Java", "Jenkins")],
    )
    w.para("Education", "heading:education", style="Heading 1")
    w.para("B.Tech, JNTU Hyderabad", "entry:education:0", bold=True)
    w.para("2015 – 2019", "entry:education:0")
    return w.done("docx_word_styles")


def docx_bold_caps_header_part() -> DocxSample:
    """No heading styles; contact details in the page header."""
    w = Writer()
    header = w.doc.sections[0].header
    header.paragraphs[0].text = "carlos.ruiz@gmail.com  |  +52 55 1234 5678"
    w.truth.extend([("carlos.ruiz@gmail.com", "email"), ("+52 55 1234 5678", "phone")])
    w.para("Carlos Ruiz", "name", bold=True, size=20)
    w.para("Supply Chain Analyst", "headline", size=12)
    w.para("PROFESSIONAL EXPERIENCE", "heading:work_experience", bold=True)
    w.para("Logistics Analyst, DHL — 2020–2023", "entry:work_experience:0", bold=True)
    for b, text in enumerate(
        (
            "Reduced late deliveries by 12% with route clustering.",
            "Owned the weekly S&OP deck.",
        )
    ):
        w.para(f"• {text}", f"bullet:work_experience:0:{b}")
    w.para("Planning Intern, Bimbo — 2019", "entry:work_experience:1", bold=True)
    w.para("• Tracked inventory for 40 SKUs.", "bullet:work_experience:1:0")
    w.para("CERTIFICATIONS", "heading:certifications", bold=True)
    w.para("APICS CPIM", "item:certifications:0")
    w.para("Six Sigma Green Belt", "item:certifications:1")
    w.para("LANGUAGES", "heading:languages", bold=True)
    w.para("Spanish (native), English (fluent)", "item:languages:0")
    return w.done("docx_bold_caps_header_part")


def docx_table_two_column() -> DocxSample:
    """The whole layout in a 1x2 table: sidebar cell, main cell."""
    w = Writer()
    table = w.doc.add_table(rows=1, cols=2)
    left, right = table.rows[0].cells
    left.paragraphs[0].text = ""
    w.para("CONTACT", "heading:contact", bold=True, target=left)
    w.para("mei.lin@gmail.com", "email", target=left)
    w.para("+65 8123 4567", "phone", target=left)
    w.para("Singapore", None, target=left)
    w.para("SKILLS", "heading:skills", bold=True, target=left)
    for skill in ("Tableau", "SQL", "Python"):
        w.para(skill, "skill", target=left)
    right.paragraphs[0].text = ""
    w.para("Mei Lin", "name", bold=True, size=22, target=right)
    w.para("Business Intelligence Analyst", "headline", size=12, target=right)
    w.para("EXPERIENCE", "heading:work_experience", bold=True, target=right)
    w.para("Grab — BI Analyst", "entry:work_experience:0", bold=True, target=right)
    w.para("2020 – Present", "entry:work_experience:0", target=right)
    w.para(
        "Built the driver earnings dashboard used by 300 ops staff.",
        "bullet:work_experience:0:0",
        style="List Bullet",
        target=right,
    )
    w.para("EDUCATION", "heading:education", bold=True, target=right)
    w.para("NUS — B.Sc. Statistics", "entry:education:0", bold=True, target=right)
    return w.done("docx_table_two_column")


DOCX_SAMPLES = [docx_word_styles, docx_bold_caps_header_part, docx_table_two_column]

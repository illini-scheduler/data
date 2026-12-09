"""Phase 1: Course Explorer ingestion.

Two interchangeable sources produce the same records:

* ``api``  - the public Course Explorer XML API, documented at https://courses.illinois.edu/cisapp/ (served
             under ``CIS_BASE``). One ``mode=detail`` request per course, the query Technology Services named
             (#10). Polite: at most 4 requests a second, 4 at a time, backing off on HTTP 202 and 429, and no
             request after 7am Central (``READ_WINDOW``); raw XML cached under data/raw/cis/ so reruns are fast.
* ``csv``  - Wade Fagen-Ulmschneider's ``course-catalog`` mirror of the same API (one CSV per term).
             Used when the API host is unreachable (see docs/DECISIONS.md D0.3).

``auto`` tries the API first, inside the 3am to 7am Central window only, and falls back to the CSV mirror.

Final exams come from the API's ``finalexam.xml`` (#11), each course at most once a week (``load_finals``).

Usage:  python -m pipeline.course_explorer --subjects CS,STAT,MATH [--source auto|api|csv] [--terms 2027-sp]
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import html
import io
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from lxml import etree

from . import db
from .config import CIS_BASE, RAW, USER_AGENT
from .timeparse import days_to_str, parse_days, parse_time

SEASONS = {"sp": "spring", "su": "summer", "fa": "fall", "wi": "winter"}
SEASON_CODE = {v: k for k, v in SEASONS.items()}
# Course Explorer term ids: '1' + year + season digit.
SEASON_DIGIT = {"spring": "1", "summer": "5", "fall": "8", "winter": "0"}

# Gen-ed attribute text (as printed in "Degree Attributes") -> (category, code).
GENED_TEXT = {
    "Advanced Composition": ("ACP", "ACP"),
    "Composition I": ("COMP1", "COMP1"),
    "Cultural Studies - US Minority": ("CS", "US"),
    "Cultural Studies - Western": ("CS", "WCC"),
    "Cultural Studies - Non-West": ("CS", "NW"),
    "Humanities - Hist & Phil": ("HUM", "HP"),
    "Humanities - Lit & Arts": ("HUM", "LA"),
    "Nat Sci & Tech - Phys Sciences": ("NAT", "PS"),
    "Nat Sci & Tech - Life Sciences": ("NAT", "LS"),
    "Quantitative Reasoning I": ("QR", "QR1"),
    "Quantitative Reasoning II": ("QR", "QR2"),
    "Social & Beh Sci - Soc Sci": ("SBS", "SS"),
    "Social & Beh Sci - Beh Sci": ("SBS", "BSC"),
}

# Normalised short type code by Course Explorer type *name* (codes like S1/L2/E3 are numbered variants).
TYPE_BY_NAME = {
    "Lecture": "LEC", "Lecture-Discussion": "LCD", "Online": "ONL", "Online Lecture": "OLC",
    "Online Lecture-Discussion": "OLD", "Discussion/Recitation": "DIS", "Online Discussion": "OD",
    "Laboratory": "LAB", "Laboratory-Discussion": "LBD", "Online Lab": "OLB", "Quiz": "Q",
    "Practice": "PR", "Seminar": "SEM", "Conference": "CNF", "Independent Study": "IND",
    "Internship": "INT", "Research": "RES", "Studio": "ST", "Study Abroad": "STA", "Travel": "TRV",
    "Packaged Section": "PKG",
}
# Components that are taken *in addition to* a lecture (see docs/DECISIONS.md D1.3).
SECONDARY_TYPES = {"DIS", "OD", "LAB", "LBD", "OLB", "Q", "PR"}


def term_parts(term: str) -> tuple[int, str]:
    """'2027-sp' -> (2027, 'spring')."""
    year, code = term.split("-")
    return int(year), SEASONS[code]


def term_label(term: str) -> str:
    year, season = term_parts(term)
    return f"{season.title()} {year}"


def term_sort_key(term: str) -> tuple[int, int]:
    year, season = term_parts(term)
    return year, ["winter", "spring", "summer", "fall"].index(season)


def parse_gened(text: str) -> list[str]:
    """'Humanities - Hist & Phil, and Cultural Studies - Non-West course.' -> ['HP', 'NW']."""
    codes: list[str] = []
    for name, (_cat, code) in GENED_TEXT.items():
        if name in text and code not in codes:
            # 'Quantitative Reasoning I' is a prefix of 'Quantitative Reasoning II'.
            if name == "Quantitative Reasoning I" and not re.search(r"Quantitative Reasoning I(?!I)", text):
                continue
            codes.append(code)
    return codes


def extract_prereq(*texts: str) -> str:
    for t in texts:
        m = re.search(r"Prerequisites?:\s*(.+)", t or "", flags=re.S)
        if m:
            return m.group(1).strip()
    return ""


def normalise_type(code: str, name: str) -> str:
    if name in TYPE_BY_NAME:
        return TYPE_BY_NAME[name]
    return re.sub(r"\d+$", "", code) or code


@dataclass
class Meeting:
    type: str
    type_name: str
    start: int | None
    end: int | None
    days: int
    building: str
    room: str
    instructors: list[str]


@dataclass
class Section:
    term: str
    crn: str
    subject: str
    number: str
    section_code: str
    part_of_term: str
    status_code: str
    enrollment_status: str
    section_title: str = ""
    section_credit_hours: str = ""
    section_text: str = ""
    section_notes: str = ""
    meetings: list[Meeting] = field(default_factory=list)
    component: str = "primary"
    link_group: str = "*"

    @property
    def type(self) -> str:
        primary = [m.type for m in self.meetings if m.type not in SECONDARY_TYPES]
        return (primary or [m.type for m in self.meetings] or [""])[0]

    @property
    def type_name(self) -> str:
        for m in self.meetings:
            if m.type == self.type:
                return m.type_name
        return ""

    @property
    def instructors(self) -> list[str]:
        out: list[str] = []
        for m in self.meetings:
            for i in m.instructors:
                if i not in out:
                    out.append(i)
        return out


@dataclass
class Course:
    term: str
    subject: str
    number: str
    title: str
    credit_hours: str
    description: str
    gened_text: str
    section_info_text: str
    schedule_info_text: str
    subject_name: str = ""

    @property
    def gened_codes(self) -> list[str]:
        return parse_gened(self.gened_text)

    @property
    def prereq_text(self) -> str:
        return extract_prereq(self.section_info_text, self.description)


# --------------------------------------------------------------------------------------------------
# Linked sections
# --------------------------------------------------------------------------------------------------

def _group_key(code: str) -> str | None:
    """'AL1' -> 'A', 'AYF' -> 'A'. Codes that don't start with two letters ('L1', 'B10') have no key."""
    if len(code) >= 2 and code[0].isalpha() and code[1].isalpha():
        return code[0].upper()
    return None


def assign_links(sections: list[Section]) -> None:
    """Infer which lectures pair with which discussions/labs for one course in one term.

    Rule (docs/DECISIONS.md D1.3):
      1. A section's component is 'primary' unless every meeting is a secondary type (DIS, LAB, ...),
         in which case the component is that type. If a course has no primary sections at all, every
         section is primary (each is a standalone choice).
      2. If every section code starts with two letters and at least one first-letter group contains two
         or more components (e.g. AL1 + AD1..ADn), sections link only within their first-letter group.
      3. Otherwise any primary may pair with any secondary of each needed type (link_group '*').
    """
    for s in sections:
        types = {m.type for m in s.meetings}
        s.component = "primary" if (not types or types - SECONDARY_TYPES) else sorted(types)[0]
    if not any(s.component == "primary" for s in sections):
        for s in sections:
            s.component = "primary"
    comps = {s.component for s in sections}
    if len(comps) <= 1:
        for s in sections:
            s.link_group = "*"
        return
    keys = {s.crn: _group_key(s.section_code) for s in sections}
    if all(keys.values()):
        groups: dict[str, set[str]] = defaultdict(set)
        for s in sections:
            groups[keys[s.crn] or ""].add(s.component)
        if any(len(c) >= 2 for c in groups.values()):
            for s in sections:
                s.link_group = keys[s.crn] or "*"
            return
    for s in sections:
        s.link_group = "*"


# --------------------------------------------------------------------------------------------------
# CSV mirror (wadefagen/datasets course-catalog)
# --------------------------------------------------------------------------------------------------

def _split_instructors(raw: str) -> list[str]:
    return [p.strip() for p in raw.split(";") if p.strip()]


def parse_catalog_csv(
    source: Path | str | io.TextIOBase, subjects: set[str] | None = None
) -> tuple[list[Course], list[Section]]:
    """Parse one term of the course-catalog CSV mirror. One CSV row = one meeting of one CRN."""
    fh: io.TextIOBase
    if isinstance(source, (str, Path)):
        fh = open(source, newline="", encoding="utf-8")  # noqa: SIM115
    else:
        fh = source
    courses: dict[tuple[str, str], Course] = {}
    sections: dict[str, Section] = {}
    with fh:
        for row in csv.DictReader(fh):
            subj, num = row["Subject"].strip(), row["Number"].strip()
            if subjects and subj not in subjects:
                continue
            term = row["YearTerm"].strip()
            key = (subj, num)
            if key not in courses:
                courses[key] = Course(
                    term=term, subject=subj, number=num, title=html.unescape(row["Name"].strip()),
                    credit_hours=row["Credit Hours"].strip(), description=html.unescape(row["Description"].strip()),
                    gened_text=row["Degree Attributes"].strip(), section_info_text=row["Section Info"].strip(),
                    schedule_info_text=row["Schedule Information"].strip(),
                )
            crn = row["CRN"].strip()
            if not crn:
                continue
            sec = sections.get(crn)
            if sec is None:
                sec = sections[crn] = Section(
                    term=term, crn=crn, subject=subj, number=num, section_code=row["Section"].strip(),
                    part_of_term=row["Part of Term"].strip(), status_code=row["Status Code"].strip(),
                    enrollment_status=row["Enrollment Status"].strip(),
                    section_title=row["Section Title"].strip(),
                    section_credit_hours=row["Section Credit Hours"].strip(),
                )
            type_name = row["Type"].strip()
            sec.meetings.append(Meeting(
                type=normalise_type(row["Type Code"].strip(), type_name), type_name=type_name,
                start=parse_time(row["Start Time"]), end=parse_time(row["End Time"]),
                days=parse_days(row["Days of Week"]), building=_clean_place(row["Building"]),
                room=row["Room"].strip(), instructors=_split_instructors(row["Instructors"]),
            ))
    by_course: dict[tuple[str, str], list[Section]] = defaultdict(list)
    for s in sections.values():
        by_course[(s.subject, s.number)].append(s)
    for secs in by_course.values():
        assign_links(secs)
    return list(courses.values()), list(sections.values())


def _clean_place(text: str | None) -> str:
    t = (text or "").strip()
    return "" if t.lower() in {"n.a.", "na", "tba"} else t


# --------------------------------------------------------------------------------------------------
# XML API
# --------------------------------------------------------------------------------------------------

def _local(el: etree._Element, name: str) -> etree._Element | None:
    found = el.xpath(f"./*[local-name()='{name}']")
    return found[0] if found else None


def _text(el: etree._Element | None, name: str | None = None) -> str:
    if el is None:
        return ""
    if name is not None:
        el = _local(el, name)
        if el is None:
            return ""
    return (el.text or "").strip()


def parse_meeting_xml(m: etree._Element) -> Meeting:
    type_el = _local(m, "type")
    code = type_el.get("code", "") if type_el is not None else ""
    name = _text(type_el)
    instructors = [
        (i.text or "").strip() for i in m.xpath("./*[local-name()='instructors']/*[local-name()='instructor']")
    ]
    return Meeting(
        type=normalise_type(code, name), type_name=name,
        start=parse_time(_text(m, "start")), end=parse_time(_text(m, "end")),
        days=parse_days(_text(m, "daysOfTheWeek")), building=_clean_place(_text(m, "buildingName")),
        room=_text(m, "roomNumber"), instructors=[i for i in instructors if i],
    )


def parse_section_el(el: etree._Element, term: str, subject: str, number: str) -> Section:
    sec = Section(
        term=term, crn=el.get("id", ""), subject=subject, number=number,
        section_code=_text(el, "sectionNumber"), part_of_term=_text(el, "partOfTerm"),
        status_code=_text(el, "statusCode"), enrollment_status=_text(el, "enrollmentStatus"),
        section_title=_text(el, "sectionTitle"), section_credit_hours=_text(el, "creditHours"),
        section_text=_text(el, "sectionText"),
        # sectionCappArea holds the major, college and cohort restrictions ("Restricted to CS and blended CS majors
        # students."), word for word after sectionNotes' level and campus ones
        section_notes=" ".join(filter(None, (_text(el, "sectionNotes"), _text(el, "sectionCappArea")))),
    )
    for m in el.xpath("./*[local-name()='meetings']/*[local-name()='meeting']"):
        sec.meetings.append(parse_meeting_xml(m))
    return sec


def _term_from_parents(root: etree._Element) -> str:
    term_el = root.xpath("./*[local-name()='parents']/*[local-name()='term']")
    if not term_el:
        raise ValueError("XML has no parents/term")
    label = (term_el[0].text or "").strip()  # 'Spring 2027'
    season, year = label.split()
    return f"{year}-{SEASON_CODE[season.lower()]}"


def parse_course_xml(data: bytes) -> tuple[Course, list[Section]]:
    """Parse /schedule/{year}/{term}/{SUBJ}/{num}.xml?mode=detail (course with detailedSections; `mode=cascade` gives
    the same, cisapi.yaml)."""
    root = etree.fromstring(data)
    subject, number = (root.get("id") or " ").split(" ", 1)
    subj_el = root.xpath("./*[local-name()='parents']/*[local-name()='subject']")
    return _course_from_el(root, _term_from_parents(root), subject, number,
                           (subj_el[0].text or "").strip() if subj_el else "")


def parse_subject_cascade(data: bytes) -> list[tuple[Course, list[Section]]]:
    """Parse /schedule/{year}/{term}/{SUBJ}.xml?mode=cascade: every course of the subject as a full CourseType with its
    detailedSections (cisapi.yaml getScheduleSubject, cisapi.xsd SubjectType cascadingCourses), each read the way
    parse_course_xml reads one course."""
    root = etree.fromstring(data)
    subject = root.get("id", "")
    term = _term_from_parents(root)
    name = _text(root, "label")
    out = []
    for el in root.xpath("./*[local-name()='cascadingCourses']/*[local-name()='cascadingCourse']"):
        ident = (el.get("id") or "").strip()  # "STAT 107" as in mode=detail; "STAT107" in the spec's example
        number = ident.split()[-1] if " " in ident else ident.removeprefix(subject)
        if not number:
            raise ValueError(f"{subject}: a cascadingCourse without a course number")
        out.append(_course_from_el(el, term, subject, number, name))
    return out


def _course_from_el(
    root: etree._Element, term: str, subject: str, number: str, subject_name: str
) -> tuple[Course, list[Section]]:
    course = Course(
        term=term, subject=subject, number=number, title=html.unescape(_text(root, "label")),
        credit_hours=_text(root, "creditHours"), description=html.unescape(_text(root, "description")),
        gened_text=_text(root, "sectionDegreeAttributes"),
        section_info_text=_text(root, "courseSectionInformation"),
        schedule_info_text=_text(root, "classScheduleInformation"),
        subject_name=subject_name,
    )
    if not course.gened_text:
        attrs = root.xpath(".//*[local-name()='genEdAttribute']")
        course.gened_text = ", and ".join((a.text or "").strip() for a in attrs)
    sections = [
        parse_section_el(el, term, subject, number)
        for el in root.xpath(".//*[local-name()='detailedSection']")
    ]
    assign_links(sections)
    return course, sections


def parse_section_xml(data: bytes) -> Section:
    """Parse /schedule/{year}/{term}/{SUBJ}/{num}/{crn}.xml (one section, mode=detail)."""
    root = etree.fromstring(data)
    term = _term_from_parents(root)
    course_el = root.xpath("./*[local-name()='parents']/*[local-name()='course']")
    subject, number = (course_el[0].get("id") or " ").split(" ", 1) if course_el else ("", "")
    return parse_section_el(root, term, subject, number)


CRN_RE = re.compile(r"^\d{5}$")


def parse_final_exams_xml(data: bytes) -> list[dict]:
    """`/schedule/{year}/{term}/{SUBJ}/{NUM}/finalexam.xml` (#11): one row per section and exam, [{"crn", "code", "date"
    (YYYY-MM-DD), "start", "end" (minutes), "room", "type"}]. "Conflict" rows are the official make-up slot for
    students with a conflict; the others are the exam itself. A course with no final exam has no events."""
    root = etree.fromstring(data)
    out: list[dict] = []
    for e in root.iter():
        if not isinstance(e.tag, str) or etree.QName(e).localname != "finalExamEvent":
            continue
        m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", _text(e, "date"))
        if not CRN_RE.match(_text(e, "crn")) or not m:
            continue
        out.append({"crn": _text(e, "crn"), "code": _text(e, "sectionId"),
                    "date": f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}",
                    "start": parse_time(_text(e, "startTime")), "end": parse_time(_text(e, "endTime")),
                    "room": _text(e, "location"), "type": _text(e, "examType")})
    return out


# Technology Services, who run Course Explorer (2026-12-04, illini-scheduler#408): `/schedule/*` is rate limited, the
# schedule data is updated between midnight and 2am, and reads are best between 3am and 7am Central. So the nightly
# build reads the API only inside that window and makes no request after it ends (#10).
CENTRAL = ZoneInfo("America/Chicago")
READ_WINDOW = (3, 7)  # hours, Central time


def window_seconds_left(now: datetime | None = None) -> float:
    """Seconds left in today's 3am to 7am Central read window; 0 outside it. CIS_ANY_HOUR=1 (nightly.yml's `any_hour`,
    by hand only) gives a whole window at any hour, for a catch-up read when the site's data is days old."""
    start, end = READ_WINDOW
    if os.environ.get("CIS_ANY_HOUR") == "1":
        return float((end - start) * 3600)
    here = (now or datetime.now(UTC)).astimezone(CENTRAL)
    if not start <= here.hour < end:
        return 0.0
    return (here.replace(hour=end, minute=0, second=0, microsecond=0) - here).total_seconds()


class PastWindow(RuntimeError):
    """The read window has ended: the request isn't made."""


# The nightly job is stopped at its timeout-minutes, which can come before the window ends: on 2026-12-07 a 3:05am start
# was stopped at 5:35am in the middle of the fall term, so nothing was published. CIS_BUDGET_MINUTES (nightly.yml) is
# how long this process may read Course Explorer in all; what isn't read by then comes from the mirror, and the run
# still finishes and publishes.
_STARTED = time.monotonic()
PROGRESS_SECONDS = 60  # a progress line this often while crawling
# On 2026-12-08 Course Explorer answered every course page with HTTP 202 after the first ~560 of each term, and the
# crawl asked again 4 times a second for an hour: 8,800 requests a term for nothing. This many 202s in a row, from any
# pages, means it's holding the crawl back, not still making one page: every request then waits BUSY_PAUSE, doubling
# up to BUSY_PAUSE_MAX while it lasts, and a 200 starts over. Not during the probe, which stops a crawl early instead.
BUSY_STREAK = 40
BUSY_PAUSE = 60.0  # seconds
BUSY_PAUSE_MAX = 600.0
# On 2026-12-09 the final exams asked Course Explorer 10,966 times for 668 pages: after the first 668 every
# finalexam.xml answered 202, and nothing paused (the cascade read leaves `patient` off). A term's final exams now
# pause on a run of 202s like the course pages, and stop at this many 202s in a row: what isn't read is due again the
# next night.
FINALS_GIVE_UP = 120
# mode=cascade (CIS_MODE): one request per subject gives every course with its sections, about 373 requests a night
# instead of about 9,330 (cisapi.yaml getScheduleSubject). Each subject's first course with sections is read again
# with mode=detail and must parse the same, or that subject is read course by course; if more than CASCADE_MISMATCH of
# the checked subjects differ, the whole term is. Slower than mode=detail, since each answer is a whole subject.
CASCADE_CONCURRENCY = 2
CASCADE_INTERVAL = 1.0  # seconds between request starts
CASCADE_MISMATCH = 0.2
CASCADE_PROBE = 10  # subjects read first: if more than half fail, the term is read course by course


def read_seconds_left(now: datetime | None = None, share: int = 1) -> float:
    """Seconds this process may still read Course Explorer: the rest of the window, and with CIS_BUDGET_MINUTES set no
    more than 1/`share` of what's left of it, so one term leaves time for the ones after it."""
    left = window_seconds_left(now)
    minutes = os.environ.get("CIS_BUDGET_MINUTES", "")
    if minutes:
        budget = max(0.0, float(minutes) * 60 - (time.monotonic() - _STARTED))
        left = min(left, budget / max(1, share))
    return left


def parse_index_xml(data: bytes, child: str) -> list[tuple[str, str]]:
    """Return (id, text) for children like <subject id='CS'>Computer Science</subject>."""
    root = etree.fromstring(data)
    return [(e.get("id", ""), (e.text or "").strip()) for e in root.iter() if etree.QName(e).localname == child]


def _differs(a: tuple[Course, list[Section]], b: tuple[Course, list[Section]]) -> str:
    """What differs between one course read two ways (mode=cascade, mode=detail), or "" when nothing does. The
    subject's name comes from the term index either way."""
    from dataclasses import asdict, replace

    ca, cb = (asdict(replace(c, subject_name="")) for c in (a[0], b[0]))
    for k in ca:
        if ca[k] != cb[k]:
            return f"course {k}"
    sa, sb = ({x.crn: asdict(x) for x in secs} for secs in (a[1], b[1]))
    if sa.keys() != sb.keys():
        return f"CRNs {sorted(sa.keys() ^ sb.keys())[:5]}"
    for crn in sorted(sa):
        for k in sa[crn]:
            if sa[crn][k] != sb[crn][k]:
                return f"CRN {crn} {k}"
    return ""


class ApiCrawler:
    """Polite Course Explorer crawler (#10): at most `concurrency` requests at a time and one starting every `interval`
    seconds (4 at a time and 4 a second by default), backing off on HTTP 202 (Course Explorer rate limiting, or still
    generating the page), pausing every request on 429 or 503 for Retry-After, and on a long run of 202s once
    `patient` (BUSY_STREAK); no request after `deadline` (`time.monotonic()`, the end of the read window). On-disk
    cache."""

    def __init__(self, cache_dir: Path = RAW / "cis", concurrency: int = 4, refresh: bool = False,
                 interval: float = 0.25, deadline: float | None = None, mode: str | None = None):
        self.cache_dir = cache_dir
        self.mode = mode or os.environ.get("CIS_MODE") or "detail"  # "cascade": one request per subject
        self._limits = (concurrency, interval)
        self.sem = asyncio.Semaphore(concurrency)
        self.refresh = refresh
        self.interval = interval
        self.deadline = deadline
        self.failed: list[tuple[str, str]] = []  # courses whose page couldn't be fetched in the last crawl
        self.requests = 0  # requests made, for the run's log
        self.codes: dict[str, int] = {}  # answers by HTTP status ("error" for network errors), for the log
        self.paused = 0.0  # seconds every request was held for Retry-After or a run of 202s
        self.patient = False  # pause on a run of 202s (BUSY_STREAK); crawl_term sets it after the probe
        self.busy_pauses = 0  # how many times, for the log
        self._busy = 0  # 202s in a row, since the last pause
        self.busy_run = 0  # 202s in a row, pauses included: a 200 or any other answer starts over
        self.give_up = 0  # with this many 202s in a row (busy_run), no more requests: they fail at once (0: never)
        self._busy_pause = BUSY_PAUSE
        self.unread: list[tuple[str, str]] = []  # courses not read before the deadline: from the mirror instead
        self.label = ""
        self.done = 0
        self.total = 0
        self._logged = time.monotonic()
        self._next = 0.0  # when the next request may start
        self._pause_until = 0.0

    async def _turn(self) -> None:
        """Wait until this request may start: `interval` after the last one, and after any Retry-After pause."""
        now = time.monotonic()
        start = max(now, self._next, self._pause_until)
        self._next = start + self.interval
        if start > now:
            await asyncio.sleep(start - now)

    def _hold(self, pause: float) -> None:
        """Every request waits `pause` seconds from now."""
        until = time.monotonic() + pause
        self.paused += max(0.0, until - max(self._pause_until, time.monotonic()))
        self._pause_until = max(self._pause_until, until)

    def _answer(self, code: int) -> None:
        """Count a run of 202s and pause every request once it's BUSY_STREAK long (only when `patient`)."""
        if code != 202:
            self._busy, self._busy_pause, self.busy_run = 0, BUSY_PAUSE, 0
            return
        self._busy += 1
        self.busy_run += 1
        if self.patient and self._busy >= BUSY_STREAK:
            self._hold(self._busy_pause)
            self.busy_pauses += 1
            self._busy, self._busy_pause = 0, min(self._busy_pause * 2, BUSY_PAUSE_MAX)

    async def get(self, client, path: str) -> bytes:  # type: ignore[no-untyped-def]
        import httpx

        cache = self.cache_dir / path.replace("?", "_")
        if cache.exists() and not self.refresh:
            return cache.read_bytes()
        delay = 2.0
        last = ""
        attempts = 8
        for attempt in range(attempts):
            async with self.sem:
                await self._turn()
                # checked here, just before the request: every page of a term is queued at once, so a check before
                # the queue let each one's first request out after the deadline
                if self.deadline is not None and time.monotonic() > self.deadline:
                    raise PastWindow(f"{path}: past the end of the read window or the run's time budget")
                if self.give_up and self.busy_run >= self.give_up:
                    raise RuntimeError(f"giving up on {path}: {self.busy_run} answers of HTTP 202 in a row")
                try:
                    r = await client.get(f"{CIS_BASE}/{path}")
                    self.requests += 1
                    self._count(str(r.status_code))
                    self._answer(r.status_code)
                    if r.status_code == 200:
                        cache.parent.mkdir(parents=True, exist_ok=True)
                        cache.write_bytes(r.content)
                        return bytes(r.content)
                    if r.status_code == 404:
                        raise FileNotFoundError(path)
                    last = f"HTTP {r.status_code}"
                    if r.status_code in (429, 503):  # every request waits, not just this one
                        ra = r.headers.get("Retry-After", "")
                        self._hold(min(float(ra), 120.0) if ra.isdigit() else 30.0)
                except FileNotFoundError:
                    raise
                except (httpx.TransportError, OSError, TimeoutError):  # network errors: back off and retry
                    self._count("error")
                    if attempt == attempts - 1:
                        raise
            # HTTP 202 = Course Explorer is still generating the page; come back shortly (capped backoff)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15.0)
        raise RuntimeError(f"giving up on {path} ({last})")

    def _count(self, code: str) -> None:
        self.codes[code] = self.codes.get(code, 0) + 1
        self.progress()

    def progress(self, force: bool = False) -> None:
        """A line every PROGRESS_SECONDS while crawling, so a slow night's log says why (2026-12-07's had none)."""
        now = time.monotonic()
        if not force and now - self._logged < PROGRESS_SECONDS:
            return
        self._logged = now
        codes = ", ".join(f"{k}: {v}" for k, v in sorted(self.codes.items())) or "none yet"
        print(f"  {self.label}: {self.done} of {self.total} course pages, {self.requests} requests ({codes}), "
              f"{self.paused:.0f} s paused for Retry-After or 202s ({self.busy_pauses} pauses for 202s)",
              file=sys.stderr, flush=True)

    async def crawl_term(
        self, term: str, subjects: set[str] | None
    ) -> tuple[list[Course], list[Section], dict[str, str]]:
        """Read one term: by subject with mode=cascade (checked against mode=detail) when `mode` is "cascade", else
        course by course with mode=detail."""
        if self.mode == "cascade":
            try:
                return await self._crawl_cascade(term, subjects)
            except PastWindow:
                raise
            except Exception as e:  # noqa: BLE001 - the per-course read is the fallback
                print(f"warn: {term}: reading by subject (mode=cascade) failed ({type(e).__name__}: {e}); "
                      "reading course by course", file=sys.stderr)
        return await self._crawl_detail(term, subjects)

    async def _crawl_cascade(
        self, term: str, subjects: set[str] | None
    ) -> tuple[list[Course], list[Section], dict[str, str]]:
        import httpx

        year, season = term_parts(term)
        self.label, self.done, self.total, self.unread, self.failed = f"{term} by subject", 0, 0, [], []
        self.sem = asyncio.Semaphore(min(self._limits[0], CASCADE_CONCURRENCY))
        self.interval = max(self._limits[1], CASCADE_INTERVAL)
        self.patient = False  # not during the probe (below)
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=120) as client:
            names = dict(parse_index_xml(await self.get(client, f"schedule/{year}/{season}.xml"), "subject"))
            wanted = [s for s in names if not subjects or s in subjects]
            self.total = len(wanted)

            async def one(s: str) -> tuple[str, list[tuple[Course, list[Section]]] | None, str]:
                try:
                    url = f"schedule/{year}/{season}/{s}.xml?mode=cascade"
                    got = parse_subject_cascade(await self.get(client, url))
                except FileNotFoundError:
                    return s, [], "ok"  # listed, but no courses this term
                except PastWindow:
                    return s, None, "unread"
                except Exception as e:  # noqa: BLE001 - this subject is read course by course instead
                    return s, None, f"failed ({type(e).__name__}: {e})"
                finally:
                    self.done += 1
                pick = next(((c, x) for c, x in got if x), None)
                if pick is None:
                    return s, got, "ok"
                try:
                    detail = parse_course_xml(await self.get(
                        client, f"schedule/{year}/{season}/{s}/{pick[0].number}.xml?mode=detail"))
                except Exception as e:  # noqa: BLE001 - kept unchecked: the other subjects' checks still count
                    return s, got, f"unchecked ({type(e).__name__})"
                why = _differs(pick, detail)
                return s, got, f"mismatch ({pick[0].subject} {pick[0].number}: {why})" if why else "checked"

            # probe: if most of the first subjects can't be read this way, stop within minutes and read the term
            # course by course, instead of retrying ~190 subjects for the night
            first = list(await asyncio.gather(*(one(s) for s in wanted[:CASCADE_PROBE])))
            bad = sum(1 for _, _, why in first if why.startswith("failed"))
            if len(first) >= CASCADE_PROBE and bad > len(first) // 2:
                raise RuntimeError(f"{bad} of the first {len(first)} subjects couldn't be read by subject")
            self.patient = True
            results = first + list(await asyncio.gather(*(one(s) for s in wanted[CASCADE_PROBE:])))
        status = {s: why for s, _, why in results}
        checked = [s for s, why in status.items() if why == "checked" or why.startswith("mismatch")]
        mismatch = [s for s in checked if status[s].startswith("mismatch")]
        for s in mismatch[:5]:
            print(f"warn: {term} {s}: mode=cascade and mode=detail differ: {status[s]}", file=sys.stderr)
        # subjects with no sections this term, or cut off by the deadline, have nothing to check
        could = [s for s, why in status.items() if why not in ("ok", "unread")]
        if len(checked) < len(could) / 2:
            raise RuntimeError(f"only {len(checked)} of {len(could)} subjects could be checked against mode=detail")
        if len(mismatch) > max(2, CASCADE_MISMATCH * len(checked)):
            raise RuntimeError(f"mode=cascade differs from mode=detail in {len(mismatch)} of {len(checked)} subjects")
        unread = [s for s, why in status.items() if why == "unread"]
        if wanted and len(unread) == len(wanted):
            raise PastWindow(f"{term}: the read window or time budget ended before any subject was read")
        again = {s for s, why in status.items() if why.startswith(("failed", "mismatch"))}
        courses: list[Course] = []
        sections: list[Section] = []
        for s, got, _ in results:
            if got is None or s in again:
                continue
            for c, secs in got:
                c.subject_name = names.get(c.subject, c.subject_name)
                courses.append(c)
                sections += secs
        unchecked = sum(1 for why in status.values() if why.startswith("unchecked"))
        print(f"{term}: {len(wanted)} subjects by subject (mode=cascade), {len(courses)} courses; "
              f"{len(checked)} checked against mode=detail ({len(mismatch)} differ), {unchecked} unchecked, "
              f"{len(unread)} unread, "
              f"{len(again)} read course by course{': ' + ', '.join(sorted(again)) if again else ''}",
              file=sys.stderr)
        failed: list[tuple[str, str]] = []
        unread_ids = [(s, "*") for s in unread]  # a whole subject from the mirror
        if again:
            c2, s2, _ = await self._crawl_detail(term, again)
            courses += c2
            sections += s2
            failed, unread_ids = list(self.failed), unread_ids + list(self.unread)
        self.failed, self.unread = failed + [u for u in unread_ids if u not in failed], unread_ids
        return courses, sections, names

    async def _crawl_detail(
        self, term: str, subjects: set[str] | None
    ) -> tuple[list[Course], list[Section], dict[str, str]]:
        import httpx

        year, season = term_parts(term)
        self.sem, self.interval = asyncio.Semaphore(self._limits[0]), self._limits[1]
        self.label, self.done, self.total, self.unread = term, 0, 0, []
        self.patient = False  # not during the probe
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=30) as client:

            async def page(s: str, n: str) -> bytes:
                try:
                    return await self.get(client, f"schedule/{year}/{season}/{s}/{n}.xml?mode=detail")
                finally:
                    self.done += 1

            subj_index = parse_index_xml(await self.get(client, f"schedule/{year}/{season}.xml"), "subject")
            names = dict(subj_index)
            wanted = [s for s, _ in subj_index if not subjects or s in subjects]
            course_ids: list[tuple[str, str]] = []
            for subj_xml in await asyncio.gather(
                *(self.get(client, f"schedule/{year}/{season}/{s}.xml") for s in wanted)
            ):
                root = etree.fromstring(subj_xml)
                subj = root.get("id", "")
                course_ids += [(subj, e.get("id", "")) for e in root.iter() if etree.QName(e).localname == "course"]
            self.total = len(course_ids)
            # Probe first: if Course Explorer is still generating most pages (HTTP 202), stop early and use the
            # mirror instead of hammering it with thousands of retries (that got GitHub's runner throttled).
            probe = course_ids[:60]
            first = await asyncio.gather(*(page(s, n) for s, n in probe), return_exceptions=True)
            skip = (FileNotFoundError, PastWindow)
            bad = sum(1 for r in first if isinstance(r, BaseException) and not isinstance(r, skip))
            if len(probe) >= 20 and bad > 0.3 * len(probe):
                raise RuntimeError(f"{bad} of the first {len(probe)} course pages not ready; skipping the API crawl")
            self.patient = True
            rest = await asyncio.gather(*(page(s, n) for s, n in course_ids[60:]), return_exceptions=True)
            results = list(first) + list(rest)
            # second pass for pages that weren't ready (HTTP 202) or failed transiently
            retry = [i for i, r in enumerate(results)
                     if isinstance(r, BaseException) and not isinstance(r, (FileNotFoundError, PastWindow))]
            if retry:
                await asyncio.sleep(30)
                again = await asyncio.gather(
                    *(self.get(client, "schedule/{}/{}/{}/{}.xml?mode=detail".format(year, season, *course_ids[i]))
                      for i in retry),
                    return_exceptions=True,
                )
                for i, r in zip(retry, again, strict=True):
                    results[i] = r
        # not read before the deadline: those courses come from the mirror, and what was read is kept
        unread = [cid for cid, r in zip(course_ids, results, strict=True) if isinstance(r, PastWindow)]
        failed = [(cid, r) for cid, r in zip(course_ids, results, strict=True)
                  if isinstance(r, BaseException) and not isinstance(r, (FileNotFoundError, PastWindow))]
        self.progress(force=True)
        tried = len(course_ids) - len(unread)
        if course_ids and not tried:
            raise PastWindow(f"{term}: the read window or time budget ended before any course page was read")
        if len(failed) > max(10, 0.1 * tried):
            raise RuntimeError(f"{len(failed)} of {tried} course pages failed, e.g. {failed[0][1]}")
        self.failed = [cid for cid, _ in failed] + unread
        self.unread = unread
        if unread:
            print(f"warn: {term}: the time budget ended with {len(unread)} of {len(course_ids)} course pages unread; "
                  "those courses come from the mirror", file=sys.stderr)
        for cid, err in failed[:10]:
            print(f"warn: {cid[0]} {cid[1]} ({term}) not fetched: {err}", file=sys.stderr)
        courses, sections = [], []
        for data in results:
            if isinstance(data, BaseException):  # failed (filled from the mirror) or 404 (listed but no page)
                continue
            c, secs = parse_course_xml(data)
            c.subject_name = names.get(c.subject, "")
            courses.append(c)
            sections += secs
        return courses, sections, names


    async def crawl_finals(self, term: str, due: list[tuple[str, str]], known: dict[str, dict], now: str) -> int:
        """Read `finalexam.xml` for the `due` courses into `known` ({"CS 124": {"checked", "rows"}}). Returns how many
        were read. Course Explorer answers 404 for a term whose final exams aren't public yet (cisapi.yaml), so when
        the first three answer 404 and no course of the term has an exam yet, it stops there and records nothing."""
        import httpx

        year, season = term_parts(term)

        async def one(client: httpx.AsyncClient, subj: str, num: str) -> str:
            try:
                data = await self.get(client, f"schedule/{year}/{season}/{subj}/{num}/finalexam.xml")
                rows = parse_final_exams_xml(data)
                result = "ok"
            except FileNotFoundError:
                rows, result = [], "404"
            except (RuntimeError, OSError, httpx.HTTPError, etree.XMLSyntaxError):  # due again next night
                return "failed"
            known[f"{subj} {num}"] = {"checked": now, "rows": rows}
            return result

        # pause on a run of 202s, and stop at FINALS_GIVE_UP of them in a row (the courses not read are due tomorrow)
        self.patient, self.give_up, self.busy_run = True, FINALS_GIVE_UP, 0
        try:
            async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=30) as client:
                probe = await asyncio.gather(*(one(client, s, n) for s, n in due[:3]))
                if probe and all(r == "404" for r in probe) and not any(v["rows"] for v in known.values()):
                    for s, n in due[:3]:
                        known.pop(f"{s} {n}", None)
                    return 0
                rest = await asyncio.gather(*(one(client, s, n) for s, n in due[3:]))
        finally:
            self.patient, self.give_up = False, 0
        return sum(1 for r in [*probe, *rest] if r != "failed")


FINALS_DAYS = 7  # final-exam times change rarely: each course is read at most weekly
FINALS_PER_NIGHT = 1000  # at most this many finalexam.xml requests a run, oldest first: ~4,500 courses take 5 nights
FINALS_DIR = RAW / "finals"  # {term}.json; the nightly workflow keeps it between runs in the Actions cache


def load_finals(conn: sqlite3.Connection, term: str, subjects: set[str] | None, crawler: ApiCrawler | None = None,
                now: datetime | None = None, state_dir: Path | None = None, read: bool = True) -> str:
    """Final exams for `term` into `final_exams` (#11): reads `finalexam.xml` for the term's courses last read
    FINALS_DAYS or more ago (never read first), inside the read window only, then writes every known course's rows.
    Without a window (or a `crawler`), or with `read` false (`--source csv`), it writes what earlier runs read."""
    now = now or datetime.now(UTC)
    path = (state_dir or FINALS_DIR) / f"{term}.json"
    known: dict[str, dict] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    ids = [(s, n) for s, n in conn.execute(
        "SELECT DISTINCT subject, number FROM sections WHERE term=? ORDER BY subject, number", (term,))
        if not subjects or s in subjects]
    cutoff = (now - timedelta(days=FINALS_DAYS)).isoformat(timespec="seconds")
    due = sorted((c for c in ids if known.get(f"{c[0]} {c[1]}", {}).get("checked", "") <= cutoff),
                 key=lambda c: known.get(f"{c[0]} {c[1]}", {}).get("checked", ""))
    waiting = len(due)
    due = due[:FINALS_PER_NIGHT]
    left = read_seconds_left(now)
    n_read = 0
    if read and due and (crawler is not None or left):
        crawler = crawler or ApiCrawler(refresh=True, deadline=time.monotonic() + left)
        n_read = asyncio.run(crawler.crawl_finals(term, due, known, now.isoformat(timespec="seconds")))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(known, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    wanted = {f"{s} {n}" for s, n in ids}
    rows = [(term, x["crn"], x["date"], x["start"], x["end"], x["room"], x["type"])
            for key, v in known.items() if key in wanted for x in v["rows"]]
    conn.execute("DELETE FROM final_exams WHERE term=?", (term,))
    conn.executemany("INSERT INTO final_exams VALUES (?,?,?,?,?,?,?)", rows)
    with_exams = sum(1 for key, v in known.items() if key in wanted and v["rows"])
    later = "" if n_read >= waiting else f", {waiting - n_read} due for a later night"
    return f"{term}: final exams for {with_exams} courses ({n_read} read now{later})"


def discover_terms_api() -> list[str]:
    """Read schedule.xml and return available terms like ['2026-fa', '2027-sp']."""
    import httpx

    r = httpx.get(f"{CIS_BASE}/schedule.xml", headers={"User-Agent": USER_AGENT}, timeout=20)
    r.raise_for_status()
    terms = []
    for _id, label in parse_index_xml(r.content, "calendarYear"):
        year = int(label)
        r2 = httpx.get(f"{CIS_BASE}/schedule/{year}.xml", headers={"User-Agent": USER_AGENT}, timeout=20)
        for _tid, tlabel in parse_index_xml(r2.content, "term"):
            season = tlabel.split()[0].lower()
            terms.append(f"{year}-{SEASON_CODE[season]}")
    return sorted(set(terms), key=term_sort_key)


def api_reachable() -> bool:
    import httpx

    try:
        r = httpx.get(f"{CIS_BASE}/schedule.xml", headers={"User-Agent": USER_AGENT}, timeout=10)
        return r.status_code == 200
    except Exception:
        return False


# --------------------------------------------------------------------------------------------------
# Load into SQLite
# --------------------------------------------------------------------------------------------------

def store(
    conn: sqlite3.Connection, term: str, courses: Iterable[Course], sections: Iterable[Section],
    source: str, checked_at: str, subject_names: dict[str, str] | None = None,
) -> int:
    year, season = term_parts(term)
    conn.execute("DELETE FROM courses WHERE term=?", (term,))
    conn.execute("DELETE FROM sections WHERE term=?", (term,))
    conn.execute("DELETE FROM meetings WHERE term=?", (term,))
    conn.execute(
        "INSERT OR REPLACE INTO terms VALUES (?,?,?,?,?,?)",
        (term, year, season, term_label(term), source, checked_at),
    )
    for subj, name in (subject_names or {}).items():
        conn.execute("INSERT OR REPLACE INTO subjects VALUES (?, ?)", (subj, name))
    conn.executemany(
        "INSERT OR REPLACE INTO courses VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (term, c.subject, c.number, c.title, c.credit_hours, c.description, " ".join(c.gened_codes),
             c.gened_text, c.prereq_text, c.section_info_text, c.schedule_info_text)
            for c in courses
        ],
    )
    return insert_sections(conn, term, sections)


def insert_sections(conn: sqlite3.Connection, term: str, sections: Iterable[Section]) -> int:
    n = 0
    for s in sections:
        m0 = next((m for m in s.meetings if m.type == s.type), s.meetings[0] if s.meetings else None)
        conn.execute(
            "INSERT OR REPLACE INTO sections VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                term, s.crn, s.subject, s.number, s.section_code, s.type, s.type_name, s.part_of_term,
                m0.start if m0 else None, m0.end if m0 else None, m0.days if m0 else 0,
                days_to_str(m0.days) if m0 else "", m0.building if m0 else "", m0.room if m0 else "",
                "; ".join(s.instructors), s.enrollment_status, s.status_code, s.section_title,
                s.section_credit_hours, s.section_text, s.section_notes, s.component, s.link_group,
            ),
        )
        for i, m in enumerate(s.meetings):
            conn.execute(
                "INSERT OR REPLACE INTO meetings VALUES (?,?,?,?,?,?,?,?,?,?)",
                (term, s.crn, i, m.type, m.start, m.end, m.days, m.building, m.room, "; ".join(m.instructors)),
            )
        n += 1
    return n


def load_term(
    conn: sqlite3.Connection, term: str, subjects: set[str] | None, source: str = "auto",
    catalog_csv: Path | None = None, checked_at: str = "", crawler: ApiCrawler | None = None, share: int = 1,
) -> tuple[int, str]:
    """Load one term from the chosen source. Returns (n_sections, source_used). `crawler`: a crawler with other limits
    (the winter term's is one request at a time and doesn't reuse its cache). `share`: this term and the ones still to
    read after it split what's left of the time budget (read_seconds_left)."""
    left = read_seconds_left(share=share)
    if source == "auto" and not left:
        why = "outside Course Explorer's 3am to 7am Central read window" if not window_seconds_left() else \
            "the run's Course Explorer time budget is used up"
        print(f"note: {term}: {why}, so the CSV mirror (#10)", file=sys.stderr)
    elif source in ("api", "auto") and (source == "api" or api_reachable()):
        # in auto mode, no request after the window ends: the courses not read by then come from the mirror
        crawler = crawler or ApiCrawler(deadline=time.monotonic() + left if source == "auto" else None)
        try:
            courses, sections, names = asyncio.run(crawler.crawl_term(term, subjects))
        except Exception as e:  # noqa: BLE001 - any crawl failure falls back to the mirror in auto mode
            if source == "api":
                raise
            print(f"warn: Course Explorer crawl of {term} failed ({type(e).__name__}: {e}); using the CSV mirror",
                  file=sys.stderr)
        else:
            if crawler.failed and catalog_csv is not None and catalog_csv.exists():
                # a few course pages failed: take just those courses from the CSV mirror
                want = set(crawler.failed)
                whole = {sj for sj, n in want if n == "*"}  # a subject not read at all (mode=cascade)
                c2, s2 = parse_catalog_csv(catalog_csv, {sj for sj, _ in want})
                courses += [c for c in c2 if (c.subject, c.number) in want or c.subject in whole]
                sections += [x for x in s2 if (x.subject, x.number) in want or x.subject in whole]
            print(f"{term}: {crawler.requests} Course Explorer requests", file=sys.stderr)
            # part read before the time budget ended, the rest from the mirror: not "cis-api", so the site's notice,
            # the status check and check_export treat it as not wholly from the API
            used = "cis-api-partial" if crawler.unread else "cis-api"
            n = store(conn, term, courses, sections, used, datetime.now(UTC).isoformat(timespec="seconds"), names)
            return n, used
    if catalog_csv is None or not catalog_csv.exists():
        raise FileNotFoundError(f"no CSV mirror for {term}: {catalog_csv}")
    courses, sections = parse_catalog_csv(catalog_csv, subjects)
    return store(conn, term, courses, sections, "wade-course-catalog", checked_at), "wade-course-catalog"


def main(argv: list[str] | None = None) -> int:
    from .fetch import catalog_path, fetch_wade, snapshot_dates

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--subjects", default="all", help="comma list, e.g. CS,STAT,MATH, or 'all'")
    ap.add_argument("--all", action="store_true", help="same as --subjects all")
    ap.add_argument("--terms", default="2026-fa,2027-sp")
    ap.add_argument("--source", choices=["auto", "api", "csv"], default="auto")
    args = ap.parse_args(argv)
    subjects = None if args.all or args.subjects == "all" else {s.strip().upper() for s in args.subjects.split(",")}
    terms = [t.strip() for t in args.terms.split(",")]
    fetch_wade(terms)
    dates = snapshot_dates()
    conn = db.connect()
    for term in terms:
        n, used = load_term(conn, term, subjects, args.source, catalog_path(term),
                            dates.get(f"course-catalog/data/{term}.csv", ""))
        print(f"{term}: {n} sections from {used}")
    conn.commit()
    return 0


if __name__ == "__main__":
    sys.exit(main())

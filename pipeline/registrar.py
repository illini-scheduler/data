"""Each live term's instruction dates, read from the Office of the Registrar's academic calendar (site DECISIONS D131).

The site's calendar export and the AI apps' term_info need the first and last day of instruction, the two 8-week parts
of term and the days with no classes. These used to be copied by hand into the site's web/lib/terms.ts at each rollover
(#28); the nightly build now reads them and exports them as meta.json `term_dates`.

The calendars index links each term's page by its name ("Fall 2026"). A page names the parts of term in a list
("A = first 8 weeks of the semester (approximately 8/24/2026 - 10/16/2026)") and then has a table of dated rows. Read:

- `start`: the row "First day of instruction for ... POT 1 ..."
- `end`: the row "Last day of instruction"
- `a_end`: the last date in the "A = first 8 weeks" line
- `b_start`: the row "POT B (2nd 8 week) courses begin", else "Classes begin M/D/YYYY after spring break" (the "B ="
  line gives the Monday before Spring Break), else the first date in the "B = second 8 weeks" line
- `breaks`: rows between the first and last day naming an all-campus holiday ("Labor Day (all-campus holiday) - no
  classes") or a break ("Fall Break", "Spring Break"), named by their words before the parenthesis or dash

A summer or winter page (#31) has no halves. Read instead:

- `start`, `end`: the rows "First day of instruction for ... POT 1 ..." (a winter's "for Winter classes") and "Last day
  of instruction for ... POT 1 ..." (a winter's "Last day of instruction and final examinations")
- `parts`: each part of term a "First day of instruction for POTs S2 and S2A" row names, with the "Last day of
  instruction for ..." row naming it: `{"S2": [first, last]}`. A winter has none
- `breaks`: as above, and a winter's "Holiday (no Winter classes)"

A winter's December dates are in the year before its name (Winter 2027 starts 12/18/2026).

A term whose page can't be found or is missing one of its dates is left out; the site then uses its hand copy or an
estimate it labels as one, and a summer or winter stays open without dates (pipeline/terms.py).

    python -m pipeline.registrar 2026-fa 2027-sp    print what the pages say
    python -m pipeline.registrar --save-fixtures 2026-fa 2027-sp 2027-wi 2027-su
                                                    save the index and those pages to fixtures/registrar/
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from datetime import date
from typing import Any

import httpx

from .config import FIXTURES, USER_AGENT
from .course_explorer import term_label

INDEX = "https://registrar.illinois.edu/academic-calendars/"
FIXTURE_DIR = FIXTURES / "registrar"
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"]
_MONTH = "(" + "|".join(m.title() for m in MONTHS) + ")"
_DATE_ROW = re.compile(rf"^{_MONTH} (\d{{1,2}})(?: ?- ?(?:{_MONTH} )?(\d{{1,2}}))?(?: at .*)?$")
_SLASH = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})")
_AFTER_BREAK = re.compile(r"^Classes begin \d+/\d+/\d{4} after spring break", re.I)
_BREAK = re.compile(r"^([A-Z][\w.' ]*?)(?:,? observed)?(?: \((?:all[- ]campus holiday|no Winter classes)\).*| Break)$")
_POTS = re.compile(r"(First|Last) day of instruction for (?:for )?POTs? ([^.]*)")


def lines(page: str) -> list[str]:
    """The page's text, one line per element, with dashes and spaces made plain."""
    page = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", page)
    text = html.unescape(re.sub(r"<[^>]+>", "\n", page))
    text = text.replace("\xa0", " ").replace("–", "-").replace("—", "-").replace("�", "-")
    return [re.sub(r"\s+", " ", ln).strip() for ln in text.split("\n") if ln.strip()]


def term_pages(index_html: str) -> dict[str, str]:
    """{"2026-fa": url} for each term the calendars index links by name."""
    out: dict[str, str] = {}
    codes = {"fall": "fa", "spring": "sp", "summer": "su", "winter": "wi"}
    for href, label in re.findall(r'<a[^>]*href="([^"]+)"[^>]*>\s*([^<]+?)\s*</a>', index_html):
        m = re.fullmatch(r"(Fall|Spring|Summer|Winter) (\d{4})", html.unescape(label).strip())
        if m:
            out.setdefault(f"{m.group(2)}-{codes[m.group(1).lower()]}", html.unescape(href))
    return out


def _iso(year: int, month: str, day: str) -> str:
    return date(year, MONTHS.index(month.lower()) + 1, int(day)).isoformat()


def rows(text: list[str], year: int, winter: bool = False) -> list[tuple[str, str, str]]:
    """(first day, last day, what) for each dated row; a row's words run until the next date. For a winter term,
    August to December are in the year before."""
    def iso(month: str, day: str) -> str:
        return _iso(year - 1 if winter and MONTHS.index(month.lower()) >= 7 else year, month, day)

    out: list[tuple[str, str, str]] = []
    for ln in text:
        m = _DATE_ROW.match(ln)
        if m:
            m1, d1, m2, d2 = m.groups()
            first = iso(m1, d1)
            out.append((first, iso(m2 or m1, d2) if d2 else first, ""))
        elif out:
            first, last, what = out[-1]
            out[-1] = (first, last, f"{what} {ln}".strip())
    return out


def _slash_dates(s: str) -> list[str]:
    return [date(int(y), int(mo), int(d)).isoformat() for mo, d, y in _SLASH.findall(s)]


def parse(page: str, term: str, url: str = "", read_on: str = "") -> dict[str, Any] | None:
    """The term's dates from its calendar page, or None when one of the four dates isn't there."""
    if term.endswith(("-su", "-wi")):
        return parse_session(page, term, url, read_on)
    year = int(term[:4])
    text = lines(page)
    a_line = next((ln for ln in text if re.match(r"^A ?= ?first 8 weeks", ln)), "")
    b_line = next((ln for ln in text if re.match(r"^B ?= ?second 8 weeks", ln)), "")
    table = rows(text, year)
    start = next((f for f, _, w in table if w.startswith("First day of instruction") and "POT 1" in w), None)
    end = next((f for f, _, w in table if w.startswith("Last day of instruction")), None)
    after_break = next((ln for ln in text if _AFTER_BREAK.match(ln)), "")
    a_dates, b_dates, resume = _slash_dates(a_line), _slash_dates(b_line), _slash_dates(after_break)
    b_start = next((f for f, _, w in table if re.match(r"POT B \(2nd 8 week\) courses begin", w)), None)
    a_end = a_dates[-1] if a_dates else None
    b_start = b_start or (resume[0] if resume else None) or (b_dates[0] if b_dates else None)
    if not (start and end and a_end and b_start):
        return None
    return {"start": start, "end": end, "a_end": a_end, "b_start": b_start, "breaks": _breaks(table, start, end),
            "source": url, "read_on": read_on}


def _breaks(table: list[tuple[str, str, str]], start: str, end: str) -> list[list[str]]:
    out = []
    for first, last, what in table:
        m = _BREAK.match(what)
        if m and start <= first <= end:
            out.append([first, last, f"{m.group(1)} Break" if what.endswith(" Break") else m.group(1)])
    return out


def parse_session(page: str, term: str, url: str = "", read_on: str = "") -> dict[str, Any] | None:
    """A summer's or winter's dates from its calendar page, or None when its first or last day isn't there."""
    winter = term.endswith("-wi")
    table = rows(lines(page), int(term[:4]), winter)
    firsts: dict[str, str] = {}
    lasts: dict[str, str] = {}
    for first, _, what in table:
        for which, pots in _POTS.findall(what):
            for code in re.findall(r"\b(?:[A-Z][A-Z0-9]*|\d+)\b", pots):
                (firsts if which == "First" else lasts).setdefault(code, first)
    if winter:
        start = next((f for f, _, w in table if w.startswith("First day of instruction for Winter")), None)
        end = next((f for f, _, w in table if w.startswith("Last day of instruction")), None)
    else:
        start, end = firsts.get("1"), lasts.get("1")
    if not (start and end):
        return None
    parts = {code: [firsts[code], lasts[code]] for code in firsts if code in lasts}
    return {"start": start, "end": end, "parts": parts, "breaks": _breaks(table, start, end), "source": url,
            "read_on": read_on}


def run(client: Any, terms: list[str], today: str | None = None) -> dict[str, dict[str, Any]]:
    """{term: dates} for each term in `terms` whose calendar could be read."""
    today = today or date.today().isoformat()
    out: dict[str, dict[str, Any]] = {}
    try:
        r = client.get(INDEX)
        r.raise_for_status()
        pages = term_pages(r.text)
    except httpx.HTTPError as e:
        print(f"warn: the Registrar's calendars index couldn't be read ({e}); no term_dates", file=sys.stderr)
        return out
    for term in terms:
        if term not in pages:
            print(f"warn: the calendars index doesn't link {term_label(term)}", file=sys.stderr)
            continue
        try:
            r = client.get(pages[term])
            r.raise_for_status()
        except httpx.HTTPError as e:
            print(f"warn: {term_label(term)} calendar couldn't be read ({e})", file=sys.stderr)
            continue
        got = parse(r.text, term, pages[term], today)
        if got:
            out[term] = got
        else:
            print(f"warn: {term_label(term)} calendar is missing a date; left out", file=sys.stderr)
    return out


def from_fixtures(terms: list[str]) -> dict[str, dict[str, Any]]:
    """The offline drill's term dates, from the saved pages."""
    out = {}
    for term in terms:
        f = FIXTURE_DIR / f"{term}.html"
        if f.exists():
            got = parse(f.read_text(encoding="utf-8"), term, f"fixtures/registrar/{term}.html", "")
            if got:
                out[term] = got
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Term dates from the Registrar's academic calendars")
    ap.add_argument("terms", nargs="*", default=["2026-fa", "2027-sp"])
    ap.add_argument("--save-fixtures", action="store_true", help="save the index and the terms' pages")
    args = ap.parse_args(argv)
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=30, follow_redirects=True) as client:
        if args.save_fixtures:
            FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
            index = client.get(INDEX).text
            (FIXTURE_DIR / "index.html").write_text(index, encoding="utf-8")
            pages = term_pages(index)
            for term in args.terms:
                (FIXTURE_DIR / f"{term}.html").write_text(client.get(pages[term]).text, encoding="utf-8")
            print(f"saved {len(args.terms) + 1} pages to {FIXTURE_DIR}")
            return 0
        print(json.dumps(run(client, args.terms), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

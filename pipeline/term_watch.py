"""Weekly check that the nightly build has rolled over to the newest term Course Explorer publishes (issue #33).

The nightly build works out the current and next term itself (pipeline/terms.py, site DECISIONS D131): the night
after Course Explorer publishes a new fall or spring term, the site moves to it. This reads the two newest calendar
years from Course Explorer's schedule index and, for each fall or spring term after the next term the site serves
now (its meta.json), the term's own page. The index lists terms months before they're published (in November 2026 it
already had Summer and Fall 2027, whose pages were 404), so a term counts only once its page lists subjects. When one
is published and the site still hasn't moved to it, the rollover didn't happen: this writes an issue body saying where
to look, term-watch.yml opens the issue, and nothing is changed here. Summers and winters need nothing: they follow.

    python -m pipeline.term_watch               # exit 0: the site has the newest term; exit 10: it doesn't
    python -m pipeline.term_watch --issue F     also write the issue body (Markdown) to F when it doesn't
"""

from __future__ import annotations

import argparse
import sys
import time
from typing import Any

import httpx

from .config import CIS_BASE, USER_AGENT
from .course_explorer import SEASON_CODE, parse_index_xml, term_label, term_parts, term_sort_key

CHANGED = 10


def get(client: Any, url: str, tries: int = 3, wait: float = 20) -> bytes | None:
    """GET with a few patient retries: Course Explorer answers HTTP 202 while it builds a page (D10.3). None = 404."""
    for i in range(tries):
        r = client.get(url)
        if r.status_code == 200:
            return bytes(r.content)
        if r.status_code == 404:
            return None
        if i < tries - 1:
            time.sleep(wait)
    raise RuntimeError(f"{url}: HTTP {r.status_code} after {tries} tries")


def _need(data: bytes | None, url: str) -> bytes:
    if data is None:
        raise RuntimeError(f"{url}: HTTP 404")
    return data


def listed_terms(client: Any, years: int = 2, wait: float = 20) -> list[str]:
    """Terms in Course Explorer's newest `years` calendar years, oldest first ("2027-sp", "2027-su", "2027-fa")."""
    url = f"{CIS_BASE}/schedule.xml"
    index = parse_index_xml(_need(get(client, url, wait=wait), url), "calendarYear")
    newest = sorted({int(label) for _, label in index if label.strip().isdigit()})[-years:]
    terms: set[str] = set()
    for year in newest:
        url = f"{CIS_BASE}/schedule/{year}.xml"
        for _, label in parse_index_xml(_need(get(client, url, wait=wait), url), "term"):
            season = label.split()[0].lower()
            if season in SEASON_CODE:
                terms.add(f"{year}-{SEASON_CODE[season]}")
    return sorted(terms, key=term_sort_key)


def newer_than(terms: list[str], next_term: str) -> list[str]:
    return [t for t in terms if term_sort_key(t) > term_sort_key(next_term)]


def is_published(client: Any, term: str, wait: float = 20) -> bool:
    """The term's own page exists and lists at least one subject."""
    year, season = term_parts(term)
    data = get(client, f"{CIS_BASE}/schedule/{year}/{season}.xml", wait=wait)
    return bool(data and parse_index_xml(data, "subject"))


def new_terms(client: Any, next_term: str, wait: float = 20) -> tuple[list[str], list[str]]:
    """(published terms after `next_term`, terms the index lists after it)."""
    listed = newer_than(listed_terms(client, wait=wait), next_term)
    return [t for t in listed if is_published(client, t, wait)], listed


def issue_title(new: list[str]) -> str:
    return f"The site hasn't moved to {term_label(new[-1])}"


def issue_body(new: list[str], current_term: str, next_term: str) -> str:
    nxt = new[-1]
    return "\n".join([
        f"Course Explorer has published **{term_label(nxt)}**, but the site still serves {term_label(current_term)} "
        f"and {term_label(next_term)}. Found by `python -m pipeline.term_watch` (term-watch.yml); see #33.",
        "",
        "The nightly build rolls over by itself the night after a new term is published (pipeline/terms.py, site "
        "DECISIONS D131). If Course Explorer published it in the last day, wait for tonight's run. Otherwise:",
        "",
        "- [ ] Open the last Nightly data run and read the **Work out tonight's terms** step: it says why it kept "
        f"{term_label(next_term)} (Course Explorer couldn't be read, or {term_label(nxt)} isn't in Wade's mirror and "
        "the run was outside the 3am to 7am Central window)",
        "- [ ] If a step after it failed, fix that; the next run rolls over",
        "- [ ] Close this issue once the site shows " + term_label(nxt),
    ]) + "\n"


def main(argv: list[str] | None = None) -> int:
    from . import terms

    ap = argparse.ArgumentParser(description="Has the site moved to the newest published term?")
    ap.add_argument("--issue", help="write an issue body (Markdown) here when it hasn't")
    ap.add_argument("--title", help="write the issue title here when it hasn't")
    args = ap.parse_args(argv)
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True) as client:
        served = terms.floor(terms.served_meta(client), terms.defaults())
        new, listed = new_terms(client, served.next)
    new = [t for t in new if terms.is_regular(t)]
    print(f"The site's next term is {served.next}. Listed after it: {', '.join(listed) or 'none'}; "
          f"published fall or spring: {', '.join(new) or 'none'}.")
    if not new:
        print("The site has the newest term.")
        return 0
    if args.issue:
        with open(args.issue, "w", encoding="utf-8") as f:
            f.write(issue_body(new, served.current, served.next))
    if args.title:
        with open(args.title, "w", encoding="utf-8") as f:
            f.write(issue_title(new))
    return CHANGED


if __name__ == "__main__":
    sys.exit(main())

"""Daily check that the nightly build has rolled over to the newest term Course Explorer publishes (issue #33).

The nightly build works out the current and next term itself (pipeline/terms.py, site DECISIONS D131): the night
after Course Explorer publishes a new fall or spring term, the site moves to it. This reads the two newest calendar
years from Course Explorer's schedule index and, for each fall or spring term after the next term the site serves
now (its meta.json), the term's own page. The index lists terms months before they're published (in November 2026 it
already had Summer and Fall 2027, whose pages were 404), so a term counts only once its page lists subjects. When one
is published and the site still hasn't moved to it, the rollover didn't happen: this writes an issue body saying where
to look, term-watch.yml opens the issue, and nothing is changed here.

Summers and winters (#33): an issue also opens when the newest published summer or winter hasn't ended and isn't in the
site's meta.json `open_terms` after 3 nights, or an open term has had no `term_dates` (its Registrar calendar couldn't
be read) for 7 nights. The nights are counted in a small JSON file (`--state`) of when each problem was first seen,
which term-watch.yml keeps between runs in the Actions cache; a lost file only restarts the count.

    python -m pipeline.term_watch               # exit 0: the site has the newest term; exit 10: it doesn't
    python -m pipeline.term_watch --issue F     also write the issue body (Markdown) to F when it doesn't
    python -m pipeline.term_watch --state F     count the nights of summer and winter problems in F
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from functools import partial
from pathlib import Path
from typing import Any

import httpx

from .config import CIS_BASE, USER_AGENT, write_json
from .course_explorer import CENTRAL, SEASON_CODE, parse_index_xml, term_label, term_parts, term_sort_key
from .retry import retryable, with_retries

CHANGED = 10
NIGHTS_NOT_OPEN = 3  # a published summer or winter missing from open_terms
NIGHTS_NO_DATES = 7  # an open term without its Registrar calendar dates


def get(client: Any, url: str, tries: int = 3, wait: float = 20) -> bytes | None:
    """GET with a few patient retries: Course Explorer answers HTTP 202 while it builds a page (D10.3). None = 404."""
    r = with_retries(partial(client.get, url), tries=tries, wait=wait)
    if r.status_code == 200:
        return bytes(r.content)
    if r.status_code == 404:
        return None
    tried = f" after {tries} tries" if retryable(r.status_code) else ""
    raise RuntimeError(f"{url}: HTTP {r.status_code}{tried}")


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


def session_problems(meta: dict[str, Any], published: list[str], today: str) -> dict[str, str]:
    """{key: what's wrong} for the summers and winters: the newest published summer and winter that haven't ended
    (meta.json `term_dates.<term>.end`) and aren't in `open_terms`, and each open term without `term_dates`."""
    open_now = [str(t) for t in meta.get("open_terms") or []]
    dates = meta.get("term_dates") or {}
    current = str(meta.get("current_term") or "")
    out = {}
    for season in ("su", "wi"):
        ts = [t for t in published if t.endswith(f"-{season}")]
        if not ts:
            continue
        t = max(ts, key=term_sort_key)
        end = (dates.get(t) or {}).get("end")
        ended = (end and end < today) or (current and term_sort_key(t) < term_sort_key(current))
        if t not in open_now and not ended:
            out[f"open:{t}"] = f"{term_label(t)} is published in Course Explorer but not in the site's open terms"
    for t in open_now:
        if t not in dates:
            out[f"dates:{t}"] = f"{term_label(t)} has no term dates: its Registrar calendar couldn't be read"
    return out


def overdue(problems: dict[str, str], seen: dict[str, str], today: str) -> tuple[dict[str, str], list[str]]:
    """(when each problem was first seen, the ones seen for long enough to open an issue). A problem that's gone is
    forgotten, so the count starts again if it comes back."""
    seen = {k: seen.get(k, today) for k in problems}
    late = [problems[k] for k, first in sorted(seen.items())
            if (date.fromisoformat(today) - date.fromisoformat(first)).days
            >= (NIGHTS_NOT_OPEN if k.startswith("open:") else NIGHTS_NO_DATES)]
    return seen, late


def session_issue_body(late: list[str]) -> str:
    return "\n".join([
        "The site's summer or winter terms are behind. Found by `python -m pipeline.term_watch` (term-watch.yml); "
        "see #33.",
        "",
        *[f"- {p}" for p in late],
        "",
        "The nightly build opens a summer or winter the night after Course Explorer publishes it (pipeline/terms.py) "
        "and reads its dates from the Registrar's calendar (pipeline/registrar.py). Open the last Nightly data run:",
        "",
        "- [ ] **Work out tonight's terms** names the winter and summer it chose",
        "- [ ] **Build the data** says whether the term's sections were read (`not loaded, not open this build`) and "
        "warns when a calendar couldn't be read or the calendars index doesn't link it",
        "- [ ] Close this issue once the site lists the term",
    ]) + "\n"


def _write(path: str | None, text: str) -> None:
    if path:
        Path(path).write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    from . import terms

    ap = argparse.ArgumentParser(description="Has the site moved to the newest published term?")
    ap.add_argument("--issue", help="write an issue body (Markdown) here when it hasn't")
    ap.add_argument("--title", help="write the issue title here when it hasn't")
    ap.add_argument("--state", help="JSON file counting the nights of summer and winter problems (read and written)")
    ap.add_argument("--today", help="the date in Central time (default today), for tests and dry runs")
    args = ap.parse_args(argv)
    today = args.today or datetime.now(CENTRAL).date().isoformat()
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True) as client:
        meta = terms.served_meta(client) or {}
        served = terms.floor(meta, terms.defaults())
        new, listed = new_terms(client, served.next)
        sessions = [t for t in listed_terms(client) if not terms.is_regular(t)][-4:]
        published = [t for t in sessions if is_published(client, t)]
    new = [t for t in new if terms.is_regular(t)]
    print(f"The site's next term is {served.next}. Listed after it: {', '.join(listed) or 'none'}; "
          f"published fall or spring: {', '.join(new) or 'none'}.")
    if new:
        _write(args.issue, issue_body(new, served.current, served.next))
        _write(args.title, issue_title(new))
        return CHANGED
    print("The site has the newest term.")
    if not args.state:
        return 0
    state = Path(args.state)
    try:
        seen = json.loads(state.read_text(encoding="utf-8")) if state.is_file() else {}
    except ValueError:
        seen = {}
    problems = session_problems(meta, published, today)
    seen, late = overdue(problems, seen, today)
    write_json(state, seen, pretty=True)
    print(f"Published summers and winters: {', '.join(published) or 'none'}; open terms "
          f"{', '.join(meta.get('open_terms') or []) or 'none'}. Problems (first seen): "
          f"{', '.join(f'{k} {v}' for k, v in seen.items()) or 'none'}.")
    if not late:
        return 0
    _write(args.issue, session_issue_body(late))
    _write(args.title, "The site's summer or winter terms are behind")
    return CHANGED


if __name__ == "__main__":
    sys.exit(main())

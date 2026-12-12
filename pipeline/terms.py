"""The site's terms, worked out every night instead of set by hand at each rollover (site DECISIONS D131, issue #108).

NEXT_TERM is the newest fall or spring term Course Explorer has published (its page lists subjects: the schedule index
names terms months before), CURRENT_TERM the fall or spring before it, and WINTER_TERM and SUMMER_TERM the newest
published winter session and summer (#30). HISTORY_TERMS, the offering history, is the 10 fall and spring terms up to
NEXT_TERM with the summers and winters after the first of those springs, and the coming winter and summer. So when
Course Explorer publishes Fall 2027 (around March 2027), that night's
build moves to Spring 2027 and Fall 2027 by itself.

The terms never move back. The floor is the later of pipeline/fetch.py's defaults and the pair the site serves now
(its meta.json), so a night Course Explorer can't be read keeps the last rollover. A new next term that Wade's mirror
doesn't have yet waits for a night inside Course Explorer's 3am to 7am Central window, when the API can be read for it.

`open_terms()` is the terms students can plan, meta.json `open_terms` (site DECISIONS D158, #31): the current, next,
winter and summer terms whose last day of instruction (the Registrar's calendar, pipeline/registrar.py) hasn't passed.

    python -m pipeline.terms                        print what tonight's build would use
    python -m pipeline.terms --write data/raw/terms.json

The nightly job writes the file and points ILLINI_TERMS at it for `make data`; pipeline/fetch.py reads it then, and uses
its defaults without it (local runs, tests).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

from .config import USER_AGENT, WADE_RAW
from .course_explorer import term_sort_key

SERVED_META = (
    "https://raw.githubusercontent.com/illini-scheduler/data/site-data/meta.json",
    "https://illini-scheduler.github.io/illini-scheduler/data/meta.json",
)
REGULAR_IN_HISTORY = 10  # fall and spring terms in the offering history, NEXT_TERM included


@dataclass(frozen=True)
class Terms:
    current: str
    next: str
    winter: str
    summer: str
    history: tuple[str, ...]


def is_regular(term: str) -> bool:
    return term.endswith(("-fa", "-sp"))


def regular_before(term: str) -> str:
    """'2027-fa' -> '2027-sp', '2027-sp' -> '2026-fa'."""
    year, season = term.split("-")
    return f"{year}-sp" if season == "fa" else f"{int(year) - 1}-fa"


def history(next_term: str, winter: str, summer: str = "") -> tuple[str, ...]:
    """The 10 fall and spring terms up to `next_term`, and every summer and winter after the first spring among them,
    up to `next_term`, with `winter` and `summer`, the coming winter session and summer, when they're later."""
    regular = [next_term]
    while len(regular) < REGULAR_IN_HISTORY:
        regular.insert(0, regular_before(regular[0]))
    first_spring = next(t for t in regular if t.endswith("-sp"))
    lo, hi = term_sort_key(first_spring), term_sort_key(next_term)
    year_lo, year_hi = int(regular[0][:4]), int(next_term[:4]) + 1
    extra = [f"{y}-{s}" for y in range(year_lo, year_hi + 1) for s in ("wi", "su")]
    extra = [t for t in extra if lo < term_sort_key(t) <= hi or t in (winter, summer)]
    return tuple(sorted(set(regular + extra), key=term_sort_key))


def resolve(published: list[str], floor: Terms) -> Terms:
    """Tonight's terms from the published terms after the floor; the floor when there are none."""
    newer = [t for t in published if is_regular(t) and term_sort_key(t) > term_sort_key(floor.next)]
    winter = newest([t for t in published if t.endswith("-wi")] + [floor.winter])
    summer = newest([t for t in published if t.endswith("-su")] + [floor.summer])
    nxt = newest(newer) if newer else floor.next
    cur = regular_before(nxt) if newer else floor.current
    return Terms(cur, nxt, winter, summer, history(nxt, winter, summer))


def newest(terms: list[str]) -> str:
    return max(terms, key=term_sort_key)


def open_terms(t: Terms, dates: dict[str, dict[str, Any]], today: str, loaded: set[str] | None = None,
               ) -> tuple[list[str], list[str]]:
    """(the terms students can plan, oldest first; notes). The current, next, winter and summer terms, leaving out a
    winter or summer before the current term, one whose last day of instruction (`dates`, meta.json `term_dates`) is
    before `today`, and one not in `loaded` (its sections couldn't be read tonight). The next term is always in. A term
    whose calendar couldn't be read stays in: it never leaves the site for a missing date."""
    out, notes = [], []
    for term in sorted({t.current, t.next, t.winter, t.summer}, key=term_sort_key):
        if term_sort_key(term) < term_sort_key(t.current):
            continue
        end = (dates.get(term) or {}).get("end")
        if term != t.next and loaded is not None and term not in loaded:
            continue
        if term != t.next and end and end < today:
            continue
        if not end:
            notes.append(f"{term}: no calendar dates; kept open")
        out.append(term)
    return out, notes


def defaults() -> Terms:
    from . import fetch

    return Terms(fetch.DEFAULT_CURRENT_TERM, fetch.DEFAULT_NEXT_TERM, fetch.DEFAULT_WINTER_TERM,
                 fetch.DEFAULT_SUMMER_TERM, tuple(fetch.DEFAULT_HISTORY_TERMS))


def floor(served: dict[str, Any] | None, base: Terms) -> Terms:
    """`base`, or the pair the site serves now when that's later: a rollover is never undone."""
    cur, nxt = (served or {}).get("current_term"), (served or {}).get("next_term")
    if not (isinstance(cur, str) and isinstance(nxt, str) and is_regular(cur) and is_regular(nxt)):
        return base
    if term_sort_key(nxt) <= term_sort_key(base.next):
        return base
    seen = [str(t) for t in (served or {}).get("history_terms") or []]
    winter = newest([base.winter, *[t for t in seen if t.endswith("-wi")]])
    summer = newest([base.summer, *[t for t in seen if t.endswith("-su")]])
    return Terms(cur, nxt, winter, summer, history(nxt, winter, summer))


def served_meta(client: Any) -> dict[str, Any] | None:
    for url in SERVED_META:
        try:
            r = client.get(url)
            if r.status_code == 200 and isinstance(r.json(), dict):
                return dict(r.json())
        except (httpx.HTTPError, ValueError):
            continue
    return None


def mirrored(client: Any, term: str) -> bool:
    try:
        return bool(client.head(f"{WADE_RAW}/course-catalog/data/{term}.csv").status_code == 200)
    except httpx.HTTPError:
        return False


def tonight(client: Any, wait: float = 20) -> tuple[Terms, list[str]]:
    """(the terms for tonight's build, notes on how they were chosen)."""
    from . import course_explorer, term_watch

    notes: list[str] = []
    base = floor(served_meta(client), defaults())
    try:
        every = term_watch.listed_terms(client, wait=wait)
        listed = [t for t in every if (is_regular(t) and term_sort_key(t) > term_sort_key(base.next))
                  or (t.endswith("-wi") and term_sort_key(t) > term_sort_key(base.winter))
                  or (t.endswith("-su") and term_sort_key(t) > term_sort_key(base.summer))]
        published = [t for t in listed if term_watch.is_published(client, t, wait)]
    except Exception as e:  # noqa: BLE001 - Course Explorer unreadable: keep the floor tonight
        notes.append(f"Course Explorer's schedule index couldn't be read ({type(e).__name__}: {e}); keeping "
                     f"{base.current} and {base.next}")
        return base, notes
    got = resolve(published, base)
    if got.next != base.next and not mirrored(client, got.next) and not course_explorer.window_seconds_left():
        notes.append(f"{got.next} is published but not in Wade's mirror yet, and it's outside Course Explorer's read "
                     f"window: keeping {base.current} and {base.next} until a night inside it")
        return Terms(base.current, base.next, got.winter, got.summer,
                     history(base.next, got.winter, got.summer)), notes
    if got.next != base.next:
        notes.append(f"rollover: {base.current} and {base.next} -> {got.current} and {got.next}")
    return got, notes


def read(path: str | os.PathLike[str] | None) -> Terms | None:
    """The terms in a file `--write` wrote, or None (no path, no file, or not a terms file)."""
    if not path or not Path(path).is_file():
        return None
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return Terms(str(d["current"]), str(d["next"]), str(d["winter"]), str(d["summer"]),
                     tuple(str(t) for t in d["history"]))
    except (ValueError, KeyError, TypeError):
        return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="The terms tonight's build uses")
    ap.add_argument("--write", help="write them as JSON here (ILLINI_TERMS points pipeline/fetch.py at it)")
    args = ap.parse_args(argv)
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True) as client:
        got, notes = tonight(client)
    for n in notes:
        print(n)
    print(f"current {got.current}, next {got.next}, winter {got.winter}, summer {got.summer}; "
          f"history {', '.join(got.history)}")
    if args.write:
        Path(args.write).parent.mkdir(parents=True, exist_ok=True)
        Path(args.write).write_text(json.dumps({**asdict(got), "history": list(got.history)}, indent=1) + "\n",
                                    encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

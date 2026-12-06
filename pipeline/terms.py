"""The site's terms, worked out every night instead of set by hand at each rollover (site DECISIONS D131, issue #108).

NEXT_TERM is the newest fall or spring term Course Explorer has published (its page lists subjects: the schedule index
names terms months before), CURRENT_TERM the fall or spring before it, and WINTER_TERM the newest published winter
session. HISTORY_TERMS, the offering history, is the 10 fall and spring terms up to NEXT_TERM with the summers and
winters after the first of those springs. So when Course Explorer publishes Fall 2027 (around March 2027), that night's
build moves to Spring 2027 and Fall 2027 by itself.

The terms never move back. The floor is the later of pipeline/fetch.py's defaults and the pair the site serves now
(its meta.json), so a night Course Explorer can't be read keeps the last rollover. A new next term that Wade's mirror
doesn't have yet waits for a night inside Course Explorer's 3am to 7am Central window, when the API can be read for it.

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
    history: tuple[str, ...]


def is_regular(term: str) -> bool:
    return term.endswith(("-fa", "-sp"))


def regular_before(term: str) -> str:
    """'2027-fa' -> '2027-sp', '2027-sp' -> '2026-fa'."""
    year, season = term.split("-")
    return f"{year}-sp" if season == "fa" else f"{int(year) - 1}-fa"


def history(next_term: str, winter: str) -> tuple[str, ...]:
    """The 10 fall and spring terms up to `next_term`, and every summer and winter after the first spring among them,
    up to `next_term` (or `winter`, the coming winter session, when it's later)."""
    regular = [next_term]
    while len(regular) < REGULAR_IN_HISTORY:
        regular.insert(0, regular_before(regular[0]))
    first_spring = next(t for t in regular if t.endswith("-sp"))
    lo, hi = term_sort_key(first_spring), term_sort_key(next_term)
    year_lo, year_hi = int(regular[0][:4]), int(next_term[:4]) + 1
    extra = [f"{y}-{s}" for y in range(year_lo, year_hi + 1) for s in ("wi", "su")]
    extra = [t for t in extra if lo < term_sort_key(t) <= hi or t == winter]
    return tuple(sorted(set(regular + extra), key=term_sort_key))


def resolve(published: list[str], floor: Terms) -> Terms:
    """Tonight's terms from the published terms after the floor; the floor when there are none."""
    newer = [t for t in published if is_regular(t) and term_sort_key(t) > term_sort_key(floor.next)]
    winters = [t for t in published if t.endswith("-wi")] + [floor.winter]
    winter = max(winters, key=term_sort_key)
    if not newer:
        return Terms(floor.current, floor.next, winter, history(floor.next, winter))
    nxt = max(newer, key=term_sort_key)
    return Terms(regular_before(nxt), nxt, winter, history(nxt, winter))


def defaults() -> Terms:
    from . import fetch

    return Terms(fetch.DEFAULT_CURRENT_TERM, fetch.DEFAULT_NEXT_TERM, fetch.DEFAULT_WINTER_TERM,
                 tuple(fetch.DEFAULT_HISTORY_TERMS))


def floor(served: dict[str, Any] | None, base: Terms) -> Terms:
    """`base`, or the pair the site serves now when that's later: a rollover is never undone."""
    cur, nxt = (served or {}).get("current_term"), (served or {}).get("next_term")
    if not (isinstance(cur, str) and isinstance(nxt, str) and is_regular(cur) and is_regular(nxt)):
        return base
    if term_sort_key(nxt) <= term_sort_key(base.next):
        return base
    winter = max([base.winter, *[t for t in (served or {}).get("history_terms") or [] if str(t).endswith("-wi")]],
                 key=term_sort_key)
    return Terms(cur, nxt, winter, history(nxt, winter))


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
                  or (t.endswith("-wi") and term_sort_key(t) > term_sort_key(base.winter))]
        published = [t for t in listed if term_watch.is_published(client, t, wait)]
    except Exception as e:  # noqa: BLE001 - Course Explorer unreadable: keep the floor tonight
        notes.append(f"Course Explorer's schedule index couldn't be read ({type(e).__name__}: {e}); keeping "
                     f"{base.current} and {base.next}")
        return base, notes
    got = resolve(published, base)
    if got.next != base.next and not mirrored(client, got.next) and not course_explorer.window_seconds_left():
        notes.append(f"{got.next} is published but not in Wade's mirror yet, and it's outside Course Explorer's read "
                     f"window: keeping {base.current} and {base.next} until a night inside it")
        return Terms(base.current, base.next, got.winter, history(base.next, got.winter)), notes
    if got.next != base.next:
        notes.append(f"rollover: {base.current} and {base.next} -> {got.current} and {got.next}")
    return got, notes


def read(path: str | os.PathLike[str] | None) -> Terms | None:
    """The terms in a file `--write` wrote, or None (no path, no file, or not a terms file)."""
    if not path or not Path(path).is_file():
        return None
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return Terms(str(d["current"]), str(d["next"]), str(d["winter"]), tuple(str(t) for t in d["history"]))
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
    print(f"current {got.current}, next {got.next}, winter {got.winter}; history {', '.join(got.history)}")
    if args.write:
        Path(args.write).parent.mkdir(parents=True, exist_ok=True)
        Path(args.write).write_text(json.dumps({**asdict(got), "history": list(got.history)}, indent=1) + "\n",
                                    encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

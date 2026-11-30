"""Is an export whole enough to publish? The nightly run calls this before it replaces `site-data` (nightly.yml).

    python -m tools.check_export [DATA_DIR]     # default web/public/data; exit 1 when it isn't

It needs `meta.json` and `search.json`, and `meta.json`'s `n_courses` at least 95% of what the site serves now: the
current `site-data` branch, or the live site before that branch exists. A failed source (a mirror down, a parser
broken by a page change) shows up as far fewer courses, and the site then keeps yesterday's data instead.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx

from pipeline.config import USER_AGENT

MIN_SHARE = 0.95
CURRENT = (
    "https://raw.githubusercontent.com/illini-scheduler/data/site-data/meta.json",
    "https://illini-scheduler.github.io/illini-scheduler/data/meta.json",
)


def current_courses() -> int | None:
    """`n_courses` the site serves now, or None when neither address answers."""
    for url in CURRENT:
        try:
            r = httpx.get(url, headers={"User-Agent": USER_AGENT}, timeout=30, follow_redirects=True)
            if r.status_code == 200:
                return int(r.json()["n_courses"])
        except (httpx.HTTPError, ValueError, KeyError):
            continue
    return None


def problems(data_dir: Path, now: int | None) -> list[str]:
    out = [f"{name} is missing" for name in ("meta.json", "search.json") if not (data_dir / name).is_file()]
    if out:
        return out
    n = int(json.loads((data_dir / "meta.json").read_text(encoding="utf-8")).get("n_courses") or 0)
    if n == 0:
        return ["meta.json has no courses"]
    if now and n < MIN_SHARE * now:
        return [f"{n} courses, under {MIN_SHARE:.0%} of the {now} the site serves now"]
    return []


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    data_dir = Path(args[0]) if args else Path("web/public/data")
    now = current_courses()
    found = problems(data_dir, now)
    for p in found:
        print(f"::error::{p}")
    if not found:
        print(f"Export looks whole (site serves {now if now is not None else 'unknown'} courses now)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())

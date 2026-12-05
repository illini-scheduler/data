"""Is an export whole enough to publish? The nightly run calls this before it replaces `site-data` (nightly.yml).

    python -m tools.check_export [DATA_DIR]     # default web/public/data; exit 1 when it isn't

It needs `meta.json` and `search.json`, and compares `meta.json` with what the site serves now: the current
`site-data` branch, or the live site before that branch exists.

- `n_courses` at least 95% of the site's. A failed source (a mirror down, a parser broken by a page change) shows up
  as far fewer courses.
- The current and next term no worse than the site's: a term the site has from the Course Explorer API (`cis-api`)
  isn't replaced by Wade's mirror, which has no restriction text and misses courses added since its snapshot. That
  happens when a run can't read the API inside its 3am to 7am Central window (#10).

When either fails, the site keeps yesterday's data instead.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx

from pipeline.config import USER_AGENT

MIN_SHARE = 0.95
API = "cis-api"
CURRENT = (
    "https://raw.githubusercontent.com/illini-scheduler/data/site-data/meta.json",
    "https://illini-scheduler.github.io/illini-scheduler/data/meta.json",
)


def current_meta() -> dict[str, Any] | None:
    """The `meta.json` the site serves now, or None when neither address answers."""
    for url in CURRENT:
        try:
            r = httpx.get(url, headers={"User-Agent": USER_AGENT}, timeout=30, follow_redirects=True)
            if r.status_code == 200:
                meta = r.json()
                if isinstance(meta, dict):
                    return meta
        except (httpx.HTTPError, ValueError):
            continue
    return None


def term_source(meta: dict[str, Any], term: str) -> str:
    entry = (meta.get("terms") or {}).get(term) or {}
    return str(entry.get("source") or "")


def problems(data_dir: Path, now: dict[str, Any] | None) -> list[str]:
    out = [f"{name} is missing" for name in ("meta.json", "search.json") if not (data_dir / name).is_file()]
    if out:
        return out
    meta = json.loads((data_dir / "meta.json").read_text(encoding="utf-8"))
    n = int(meta.get("n_courses") or 0)
    if n == 0:
        return ["meta.json has no courses"]
    if not now:
        return []
    served = int(now.get("n_courses") or 0)
    if served and n < MIN_SHARE * served:
        out.append(f"{n} courses, under {MIN_SHARE:.0%} of the {served} the site serves now")
    for key in ("current_term", "next_term"):
        term = meta.get(key)
        if term and term_source(now, term) == API and term_source(meta, term) != API:
            out.append(f"{term} from {term_source(meta, term) or 'no source'}, but the site has it from {API} "
                       "(outside Course Explorer's 3am to 7am Central window, or the API was busy)")
    return out


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    data_dir = Path(args[0]) if args else Path("web/public/data")
    now = current_meta()
    found = problems(data_dir, now)
    for p in found:
        print(f"::error::{p}")
    if not found:
        served = now.get("n_courses") if now else None
        print(f"Export looks whole (site serves {served if served is not None else 'unknown'} courses now)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())

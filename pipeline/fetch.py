"""Download the public source files (Wade's datasets) into data/raw/wade/ with a simple cache.

Also records when each upstream file was last changed (from a tiny blob-less git clone of
wadefagen/datasets) so the UI can say "enrollment status as of <date>".
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from . import terms as _terms
from .config import RAW, USER_AGENT, WADE_RAW

WADE_DIR = RAW / "wade"
DATES_FILE = WADE_DIR / "snapshot_dates.json"

STATIC_FILES = [
    "gpa/uiuc-gpa-dataset.csv",
    "geneds/gened-courses.csv",
    "teachers-ranked-as-excellent/highly-ranked-instructors.csv",  # TRE to Summer 2025, ISG FLEX Award after
]

# The terms (site DECISIONS D131): worked out each night by pipeline/terms.py from what Course Explorer has published,
# and read here from the file ILLINI_TERMS names. These defaults are the floor, used without that file (local runs,
# tests) and never gone back past: there's nothing to change here at a rollover.
DEFAULT_HISTORY_TERMS = [
    "2022-fa", "2023-sp", "2023-su", "2023-fa", "2024-wi", "2024-sp", "2024-su", "2024-fa", "2025-wi", "2025-sp",
    "2025-su", "2025-fa", "2026-wi", "2026-sp", "2026-su", "2026-fa", "2027-wi", "2027-sp",
]
DEFAULT_CURRENT_TERM = "2026-fa"
DEFAULT_NEXT_TERM = "2027-sp"
# The coming winter session (Winter 2027 runs Dec 18, 2026 to Jan 15, 2027). Wade's mirror adds a winter only after
# it's over, so this one is read from the Course Explorer API like the current and next term (#269).
DEFAULT_WINTER_TERM = "2027-wi"
# The newest published summer (#30). Course Explorer publishes a summer around March and Wade's mirror adds it only
# after it's over, so a summer the mirror doesn't have is read from the API too.
DEFAULT_SUMMER_TERM = "2026-su"

_tonight = _terms.read(os.environ.get("ILLINI_TERMS"))
# Terms used for offering history (Phase 4): the last 10 fall and spring terms with the summers and winters between
HISTORY_TERMS = list(_tonight.history) if _tonight else DEFAULT_HISTORY_TERMS
CURRENT_TERM = _tonight.current if _tonight else DEFAULT_CURRENT_TERM
NEXT_TERM = _tonight.next if _tonight else DEFAULT_NEXT_TERM
WINTER_TERM = _tonight.winter if _tonight else DEFAULT_WINTER_TERM
SUMMER_TERM = _tonight.summer if _tonight else DEFAULT_SUMMER_TERM

def catalog_path(term: str) -> Path:
    return WADE_DIR / "course-catalog" / "data" / f"{term}.csv"


def _download(rel: str, max_age: timedelta, client: httpx.Client) -> Path:
    dest = WADE_DIR / rel
    if dest.exists() and datetime.now(UTC) - datetime.fromtimestamp(dest.stat().st_mtime, UTC) < max_age:
        return dest
    r = client.get(f"{WADE_RAW}/{rel}")
    r.raise_for_status()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(r.content)
    tmp.replace(dest)
    return dest


def fetch_wade(terms: list[str] | None = None, max_age_hours: float = 20) -> list[Path]:
    """Download static datasets + one catalog CSV per term. Cached for `max_age_hours`."""
    rels = STATIC_FILES + [f"course-catalog/data/{t}.csv" for t in (terms or HISTORY_TERMS)]
    out = []
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=300, follow_redirects=True) as client:
        for rel in rels:
            try:
                out.append(_download(rel, timedelta(hours=max_age_hours), client))
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 404 and rel.startswith("course-catalog/data/"):
                    # not mirrored (yet): the current, next and winter term are read from the API (run.py), and a
                    # missing summer or winter is left out of the history
                    print(f"note: {rel} isn't in Wade's mirror", file=sys.stderr)
                    continue
                if (WADE_DIR / rel).exists():
                    print(f"warn: could not refresh {rel} ({e}); using cached copy", file=sys.stderr)
                    out.append(WADE_DIR / rel)
                else:
                    raise
            except httpx.HTTPError as e:
                if (WADE_DIR / rel).exists():
                    print(f"warn: could not refresh {rel} ({e}); using cached copy", file=sys.stderr)
                    out.append(WADE_DIR / rel)
                else:
                    raise
    record_snapshot_dates(rels)
    return out


def record_snapshot_dates(rels: list[str]) -> dict[str, str]:
    """Last upstream commit date per file, via a blob-less shallow clone (commits + trees only)."""
    repo = RAW / "wade-git"
    dates = snapshot_dates()
    try:
        if not repo.exists():
            subprocess.run(
                ["git", "clone", "-q", "--filter=blob:none", "--no-checkout", "--shallow-since=2025-01-01",
                 "https://github.com/wadefagen/datasets.git", str(repo)],
                check=True, timeout=120,
            )
        else:
            subprocess.run(["git", "-C", str(repo), "fetch", "-q", "--filter=blob:none", "origin"],
                           check=True, timeout=120)
            subprocess.run(["git", "-C", str(repo), "update-ref", "HEAD", "FETCH_HEAD"], check=True, timeout=30)
        for rel in rels:
            r = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%cI", "--", rel],
                               capture_output=True, text=True, timeout=60)
            if r.stdout.strip():
                dates[rel] = r.stdout.strip()
    except (subprocess.SubprocessError, OSError) as e:
        print(f"warn: could not read upstream dates ({e}); falling back to download time", file=sys.stderr)
        for rel in rels:
            p = WADE_DIR / rel
            if rel not in dates and p.exists():
                dates[rel] = datetime.fromtimestamp(p.stat().st_mtime, UTC).isoformat(timespec="seconds")
    DATES_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATES_FILE.write_text(json.dumps(dates, indent=1, sort_keys=True))
    return dates


def snapshot_dates() -> dict[str, str]:
    if DATES_FILE.exists():
        return dict(json.loads(DATES_FILE.read_text()))
    return {}


if __name__ == "__main__":
    for p in fetch_wade():
        print(p)

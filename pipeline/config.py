"""Shared paths, constants and the one way to write a JSON file."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
# A checkout of the site's repository (illini-scheduler/illini-scheduler), for the few files the pipeline reads from
# it: web/lib/terms.ts and web/lib/search.ts. CI clones it into site/; SITE_DIR points somewhere else.
SITE = Path(os.environ.get("SITE_DIR", ROOT / "site"))
DATA = ROOT / "data"
RAW = DATA / "raw"
DB_PATH = DATA / "illini.db"
FIXTURES = ROOT / "fixtures"
WEB_DATA = ROOT / "web" / "public" / "data"
NOTES_DIR = DATA / "notes"

USER_AGENT = "illini-scheduler/0.1 (student course planner; +https://github.com/illini-scheduler/data)"

WADE_RAW = "https://raw.githubusercontent.com/wadefagen/datasets/main"
CIS_BASE = "https://courses.illinois.edu/cisapp/explorer"

# The four reference courses used for fixtures and spot checks.
REFERENCE_COURSES = [("CS", "124"), ("MATH", "221"), ("STAT", "107"), ("RHET", "105")]


def write_json(path: Path, obj: Any, *, pretty: bool = False, sort_keys: bool = False) -> None:
    """UTF-8 with non-ASCII text left as it is. Compact, or one field per line (`pretty`) for files people read in a
    diff. Written beside `path` and renamed over it, so a stopped run never leaves half a file."""
    text = json.dumps(obj, ensure_ascii=False, sort_keys=sort_keys, indent=1 if pretty else None,
                      separators=None if pretty else (",", ":"))
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(text + ("\n" if pretty else ""), encoding="utf-8", newline="\n")
    part.replace(path)

"""Shared paths and constants."""

from __future__ import annotations

import os
from pathlib import Path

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

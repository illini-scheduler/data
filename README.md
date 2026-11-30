# Illini Scheduler data

The data behind [Illini Scheduler](https://illini-scheduler.github.io/illini-scheduler/), an unofficial course planner
for UIUC students. A Python pipeline reads public sources into SQLite (`data/illini.db`) and exports the compact JSON
the site, its MCP server and its HTTP API serve. The site's code is in
[illini-scheduler/illini-scheduler](https://github.com/illini-scheduler/illini-scheduler).

This repository was split out of the site's on 2026-11-30 with its history (illini-scheduler#335). Until that move is
finished, the site's repository still has its own copy; the site switches to this repository's `site-data` branch in
illini-scheduler#337.

| Path | What's there |
| --- | --- |
| `pipeline/` | Python 3.11+: ingest (`course_explorer.py`, `gpa.py`, `rmp.py`, `availability.py`, `live_seats.py`...), instructor matching (`names.py`), degree and credit data (`degrees.py`, `catalog_import.py`, `ap_credit.py`), `export.py`, and `run.py`, which runs it all. Tests in `pipeline/tests/` |
| `data/` | Hand-kept data, committed: `degrees/*.yaml`, `ap-credit/`, `ib-credit/`, `test-credit/`, `notes/`, `buildings.csv`, `name_overrides.csv`, `renumbered.csv`, `watch.txt`. Generated, never committed: `illini.db`, `raw/`, `availability/` |
| `fixtures/` | Real data saved from each source for offline tests. Never written by hand ([fixtures/README.md](fixtures/README.md)) |
| `docs/` | `DEGREE-DATA.md`, `AP-CREDIT.md` and `REDDIT.md`: the hand-kept data formats and the Reddit job. Every exported file and field is documented in the site repository's [docs/API.md](https://github.com/illini-scheduler/illini-scheduler/blob/main/docs/API.md); `tools/api_docs.py` checks the export against it (from `site/`) |
| `site/` | A shallow clone of the site's repository (`make site`, git ignores it). The pipeline reads `web/lib/terms.ts` and `web/lib/search.ts` from it, and the tests read `docs/API.md`; `SITE_DIR` points elsewhere |

## Commands

```sh
pip install -r requirements.txt
make site                          # clone the site's repository into site/, once
make data-quick                    # CS, MATH, STAT, RHET only; `make data` for everything
python -m pipeline.run --fixtures  # fully offline build from fixtures/
make test                          # pytest (PYTEST_ARGS="-n auto" for every core)
make lint                          # ruff and mypy
```

The export goes to `web/public/data/`, the same path the site's build reads.

## Nightly data

`nightly.yml` runs at 09:00 UTC (and by hand, with more minutes for Rate My Professors when its cache is cold). It
refreshes every source with `make data SOURCE=csv`, runs `make lint` and `make test`, checks `docs/API.md` against the
export (`tools/api_docs.py`) and that the export is whole (`tools/check_export.py`: `meta.json`, `search.json`, and at
least 95% of the courses the site serves now). Then it force-pushes `web/public/data/` as the one commit on the
`site-data` branch, with `meta.json` at its root. If any step fails, nothing is published and the site keeps the last
good data. `data/unmatched.csv` and the export's `meta.json` are kept as the run's `nightly-report` artifact for 30 days.

## Automation

| Workflow | When | What |
| --- | --- | --- |
| `nightly.yml` | 09:00 UTC, manual | Refreshes every source, checks the export and publishes it to `site-data` (above) |
| `availability.yml` | Daily 04:17 UTC | Reads every course page of the next and current term (~1 request per second) for seat status, section rows and final exams; force-pushes `data/availability/*.json` to the one-commit `availability` branch |
| `live-seats.yml` | Scheduled every 10 minutes (GitHub runs it a few times a day) | Re-reads the busiest next-term courses and those on `data/watch.txt` and force-pushes `live.json` to the one-commit `live-seats` branch; the site's Just opened polls it (`meta.json`'s `live_url`) |
| `term-watch.yml` | Mondays | Opens an issue here with the rollover checklist when Course Explorer publishes a new term |
| `citl-watch.yml` | Mondays | Opens an issue here with the diff when CITL's AP, IB, SAT or ACT tables change |
| `data-check.yml` | The 10th of January, April, July and October | Opens the quarterly data check issue here |
| `reddit.yml` | Sundays | r/UIUC course and instructor signal (docs/REDDIT.md), once the Reddit secrets are set |
| `fetch-data.yml` | Manual | Refreshes `fixtures/` from the live sources and pushes it to `data/refresh-fixtures` for a pull request |
| `ci.yml` | Every push and pull request | ruff, mypy, pytest; branch names |

`live-seats`, `availability` and `site-data` are one commit each, replaced by their workflow. Never branch from them
or merge them. They moved here from the site's repository on 2026-11-30 (illini-scheduler#338).

## Rules

- Facts the site shows (degree requirements, AP, IB, SAT and ACT credit, restrictions, sections, grades) are copied
  word for word from their source or parsed by tested code. Never write, guess or fill them in from memory. If a source
  can't be read, leave the data empty and say so.
- Nothing behind a NetID login (Self-Service, Canvas, DARS) is ever fetched or scraped.
- The exported JSON is a public API: a new field needs a row in the site repository's `docs/API.md` (merge that
  first: this repository's tests and nightly run check against it), and renaming or removing one, or
  changing its meaning, also raises `DATA_FORMAT` in `pipeline/export.py`.
- Fixtures are saved from the real source with the commands in `fixtures/README.md`, never edited by hand.
- Work on a `type/short-name` branch (`feature/`, `fix/`, `docs/`, `chore/`, `data/`) and merge through a pull request.
  The `data:` commit prefix is reserved for the bots.

The site's [CONTRIBUTING.md](https://github.com/illini-scheduler/illini-scheduler/blob/main/CONTRIBUTING.md) has the
rest: reviews, issues and how sources are credited.

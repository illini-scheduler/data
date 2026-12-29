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
| `pipeline/` | Python 3.11+: ingest (`course_explorer.py`, `gpa.py`, `rmp.py`...), instructor matching (`names.py`), degree and credit data (`degrees.py`, `catalog_import.py`, `ap_credit.py`), `export.py`, and `run.py`, which runs it all. Tests in `pipeline/tests/` |
| `data/` | Hand-kept data, committed: `degrees/*.yaml`, `ap-credit/`, `ib-credit/`, `test-credit/`, `notes/`, `buildings.csv`, `name_overrides.csv`, `renumbered.csv`. Generated, never committed: `illini.db`, `raw/` |
| `fixtures/` | Real data saved from each source for offline tests. Never written by hand ([fixtures/README.md](fixtures/README.md)) |
| `docs/` | `DEGREE-DATA.md` and `AP-CREDIT.md`: the hand-kept data formats. Every exported file and field is documented in the site repository's [docs/API.md](https://github.com/illini-scheduler/illini-scheduler/blob/main/docs/API.md); `tools/api_docs.py` checks the export against it (from `site/`) |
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

`nightly.yml` is scheduled at 08:23, 09:23, 10:23 and 11:23 UTC (and runs by hand, with more minutes for Rate My
Professors when its cache is cold). GitHub starts scheduled runs late, sometimes by hours, so its first job
(`tools/nightly_gate.py`) lets a scheduled run read only with at least 90 minutes of Course Explorer's 3am to 7am
Central window left, and only until `site-data` has that day's export with the next term from the API; the other runs
stop there and publish nothing. A run started by hand always reads; with `any_hour` it also reads Course Explorer
outside the window (`CIS_ANY_HOUR=1`), for a catch-up when the site's data is days old, and with `skip_tests` it skips
`make lint`, `make test` and the `docs/API.md` check, but never `tools/check_export.py`. It refreshes every source with
`make data SOURCE=auto`, runs `make lint` and `make test`, checks `docs/API.md` against the export
(`tools/api_docs.py`) and that the export is whole (`tools/check_export.py`: `meta.json`, `search.json`, at least 95%
of the courses the site serves now, and no current or next term the site has from the API replaced by Wade's mirror).
Then its `publish` job force-pushes `web/public/data/` as the one commit on the `site-data` branch, with `meta.json` at
its root. The ruleset blocks force pushes on every branch, so it pushes with a write deploy key titled `nightly.yml`,
the secret `SITE_DATA_DEPLOY_KEY` of the `site-data` environment (deployments from `main` only), as the site's
`status.yml` and `release.yml` do (site DECISIONS D140, D145).
If the publish job fails, "Re-run failed jobs" on the run publishes the same checked export again (it's kept for 7
days) without reading the sources again. `publish-check.yml` (manual) checks the key can still push: it force-pushes and
deletes a scratch branch, and never touches `site-data`.
If any step fails, nothing is published and the site keeps the last good data. `data/unmatched.csv` and the export's `meta.json` are kept as the run's `nightly-report` artifact for 30 days.

## Course Explorer

Technology Services, who run Course Explorer, asked on 2026-12-04 that its API (documented at
https://courses.illinois.edu/cisapp/) be read only between 3am and 7am Central, after its nightly update, with the
query they named (illini-scheduler#408). So, in `pipeline/course_explorer.py` (#10):

- The nightly reads each subject with one `/schedule/{year}/{term}/{SUBJ}.xml?mode=cascade` request
  (`CIS_MODE=cascade` in `nightly.yml`), which the API's spec says gives every course with all its sections: about
  373 requests a night instead of about 9,330 (2026-12-08). Each subject's first course with sections is read again
  with `mode=detail` and must parse the same (`_differs`); a subject that differs or can't be read is read course by
  course, and the whole term is if more than 20% of the checked subjects differ, if fewer than half could be checked,
  or if more than half of the first 10 subjects fail. Two requests at a time, one a second.
- Course by course (`CIS_MODE=detail`, and the fallback), each course is one
  `/schedule/{year}/{term}/{SUBJ}/{NUM}.xml?mode=detail` request, the query Technology Services named.
- `ApiCrawler` makes at most 4 requests at a time and starts at most 4 a second. It backs off on HTTP 202 and pauses
  every request for `Retry-After` on 429 or 503. After 40 answers of 202 in a row, from any pages, every request waits
  60 seconds, doubling up to 10 minutes, until a 200 (`BUSY_STREAK`). On 2026-12-08 every page answered 202 after the
  first ~560 of each term, and the crawl asked again 4 times a second for an hour: about 8,800 requests a term for
  nothing. Not during the first 60 pages, which still stop the crawl early if most aren't ready.
- No request is made outside the window (`window_seconds_left`), checked when each request's turn comes. With
  `SOURCE=auto`, a term the nightly can't read inside it comes from Wade's mirror instead.
- The nightly reads for at most `CIS_BUDGET_MINUTES` (120) in all, inside a 200-minute job, so it always finishes
  and publishes (`read_seconds_left`). The current, next and winter terms split what's left, and what one doesn't use
  passes to the next. Pages read before the budget ends are kept and only the unread courses come from the mirror;
  such a term is labelled `cis-api-partial`, which the site, its status check and `tools/check_export.py` treat as not
  wholly from the API. On 2026-12-07 there was no budget: the 150-minute job was stopped at 5:35am in the middle of
  the fall term and nothing was published.
- Every 60 seconds the crawl logs its progress: pages read, requests, answers by HTTP status, and time paused for
  `Retry-After` or a run of 202s.
- `nightly.yml` tries once an hour from 08:23 to 11:23 UTC and reads on the first try with 90 minutes of the window
  left ("Nightly data"); `term-watch.yml` starts at 11:53 UTC.

**Terms roll over by themselves** (site DECISIONS D131). Before each nightly read, `python -m pipeline.terms` makes
the newest fall or spring term Course Explorer has published (its page lists subjects) the next term, the term before
it the current one, and the newest published winter and summer the coming winter and summer (#30), read from the
API while the mirror doesn't have them; the offering history is the 10 fall and spring terms up to the next term with
the summers and winters after the first of those springs, and the coming ones. It never goes back
past the pair the site serves, and a new term Wade's mirror doesn't have yet waits for a night inside the read window.
`pipeline/fetch.py` holds only the floor. The same night, `pipeline/registrar.py` reads the four terms' dates from the
Registrar's academic calendars into `meta.json` `term_dates`, a summer's parts of term included. `meta.json`
`open_terms` lists the ones students can plan: the current, next, winter and summer terms whose last day of
instruction hasn't passed and whose sections were read (a term with no dates stays in). Course files have sections for
each (#31, #32).

A nightly reads the current and next term: one term index, one subject list per subject and one page per course,
about 9,330 requests (2026-fa: 1 + 183 + 4,461; 2027-sp: 1 + 188 + 4,493). Before #9 and #10, `availability.yml`
read the same ~8,950 course pages from Course Explorer's website every day at 04:17 UTC (10:17pm Central), and
`live-seats.yml` re-read the busiest courses every 10 minutes, all outside the window.

Final exams come from `/schedule/{year}/{term}/{SUBJ}/{NUM}/finalexam.xml` (#11): `load_finals` reads each course at
most once every 7 days, at most 1,000 a night, oldest first, and keeps what it read in `data/raw/finals/{term}.json`,
which `nightly.yml` saves in the Actions cache. A term whose final exams aren't public yet answers 404, so after 3 such
answers it stops for the night.

## Automation

| Workflow | When | What |
| --- | --- | --- |
| `nightly.yml` | 09:00 UTC, manual | Refreshes every source, checks the export and publishes it to `site-data` (above) |
| `term-watch.yml` | Daily, 11:53 UTC | Keeps every scheduled workflow switched on (GitHub turns them off after 60 days without activity). Opens an issue here if Course Explorer has published a newer fall or spring term and the site still hasn't moved to it (the nightly rolls over by itself: `pipeline/terms.py`, below), a published summer or winter isn't in `open_terms` after 3 nights, or an open term has had no dates for 7 nights. The nights are counted in a file kept in the Actions cache |
| `catalog.yml` | The 1st of each month | When catalog.illinois.edu moves to a new year, re-reads every program (`catalog_import --prune`), opens a pull request with what changed, runs CI on it and merges it when CI passes. Fails and opens an issue here when the catalog can't be read |
| `citl-watch.yml` | Mondays | Opens an issue here with the diff when CITL's AP, IB, SAT or ACT tables change |
| `data-check.yml` | The 10th of January, April, July and October | Opens the quarterly data check issue here |
| `fetch-data.yml` | Manual | Refreshes `fixtures/` from the live sources and pushes it to `data/refresh-fixtures` for a pull request |
| `ci.yml` | Every push and pull request | ruff, mypy, pytest; branch names |
| `publish-check.yml` | Manual | Checks `nightly.yml`'s deploy key can still force-push past the ruleset, on a scratch branch |

`site-data` is one commit, replaced by `nightly.yml`. Never branch from it or merge it. It moved here from the site's
repository on 2026-11-30 (illini-scheduler#338).

## No seat status

Technology Services, who run Course Explorer, asked on 2026-12-04 that outside apps not keep the seat status of
thousands of sections in sync (illini-scheduler#408, the site's DECISIONS D114). So nothing here reads seat status:
`live-seats.yml`, `availability.yml` and their code were removed (#9), and their `live-seats` and `availability`
branches deleted. Format 2 dropped the empty seat fields from the export (#35); the course feeds are still written,
with no items. The site's "Check seats now" reads one course's page
when a student asks (illini-scheduler#410).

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
  Dependabot's own `dependabot/...` branches pass the branch-name check too.
  The `data:` commit prefix is reserved for the bots.

The site's [CONTRIBUTING.md](https://github.com/illini-scheduler/illini-scheduler/blob/main/CONTRIBUTING.md) has the
rest: reviews, issues and how sources are credited.

"""`make data`: fetch sources, build data/illini.db, export JSON for the web app."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

from . import db
from .config import DATA, RAW, USER_AGENT
from .fetch import (
    CURRENT_TERM,
    HISTORY_TERMS,
    NEXT_TERM,
    SUMMER_TERM,
    WADE_DIR,
    WINTER_TERM,
    catalog_path,
    fetch_wade,
    snapshot_dates,
)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--subjects", default="all")
    ap.add_argument("--terms", default=",".join(HISTORY_TERMS))
    coming = (WINTER_TERM, SUMMER_TERM)  # read from the API while Wade's mirror doesn't have them (#269, #30)
    ap.add_argument("--source", choices=["auto", "api", "csv"], default="auto",
                    help="Course Explorer source for the current and next term (history always uses the CSV mirror)")
    ap.add_argument("--no-rmp", action="store_true", help="skip Rate My Professors")
    ap.add_argument("--skip-export", action="store_true")
    ap.add_argument("--export-only", action="store_true",
                    help="no fetching: export JSON from the data/illini.db already there (CI's pull request check)")
    ap.add_argument("--fixtures", action="store_true",
                    help="offline drill: build only from the committed fixtures/ (no network at all)")
    args = ap.parse_args(argv)
    subjects = None if args.subjects == "all" else {s.strip().upper() for s in args.subjects.split(",")}
    terms = [t.strip() for t in args.terms.split(",") if t.strip()]

    from . import (
        buildings,
        course_explorer,
        exam_format,
        export,
        gpa,
        instructors,
        materials_text,
        offerings,
        registrar,
        renumbered,
        transit,
    )

    if args.export_only:
        from . import config

        if not config.DB_PATH.exists():
            log(f"no {config.DB_PATH}: run `make data` first")
            return 1
        conn = db.connect(config.DB_PATH)
        log("export JSON from the existing database")
        log(f"  {export.run(conn, config.WEB_DATA, rename=renumbered.Renamer(renumbered.load()))}")
        conn.close()
        return 0

    if args.fixtures:
        from .config import FIXTURES

        log("offline: using committed fixtures (4 reference courses)")
        terms = [t for t in terms if (FIXTURES / "course-catalog" / f"{t}.csv").exists()]
        cat_path = lambda t: FIXTURES / "course-catalog" / f"{t}.csv"  # noqa: E731
        gpa_path, gened_path = FIXTURES / "gpa" / "uiuc-gpa-dataset.csv", FIXTURES / "gpa" / "gened-courses.csv"
        tre_path = FIXTURES / "none.csv"
        osm_path: Path | None = FIXTURES / "osm" / "campus.json"
        gtfs_path: Path | None = FIXTURES / "mtd" / "google_transit.zip"
        dates: dict[str, str] = {}
        args.source, args.no_rmp = "csv", True
    else:
        log("fetching sources")
        fetch_wade(terms)
        dates = snapshot_dates()
        cat_path = catalog_path
        # a summer or winter Wade's mirror doesn't have is left out (the live terms come from the API, D131)
        terms = [t for t in terms if t in (CURRENT_TERM, NEXT_TERM, *coming) or cat_path(t).exists()]
        gpa_path, gened_path = WADE_DIR / "gpa" / "uiuc-gpa-dataset.csv", WADE_DIR / "geneds" / "gened-courses.csv"
        tre_path = WADE_DIR / "teachers-ranked-as-excellent" / "highly-ranked-instructors.csv"
        try:
            osm_path = buildings.fetch()
        except buildings.BuildingsUnavailable as e:  # the site builds without locations, as it does without RMP
            log(f"  OpenStreetMap unavailable, no building locations this build: {e}")
            osm_path = None
        try:
            gtfs_path = transit.fetch()
        except transit.TransitUnavailable as e:  # no bus times this build; the rest of the site is unchanged
            log(f"  MTD's timetable unavailable, no bus times this build: {e}")
            gtfs_path = None
    conn = db.connect()
    db.set_meta(conn, "built_at", datetime.now(UTC).isoformat(timespec="seconds"))
    db.set_meta(conn, "current_term", CURRENT_TERM)
    db.set_meta(conn, "next_term", NEXT_TERM)
    db.set_meta(conn, "subjects", args.subjects)

    log("phase 1: Course Explorer")
    # the terms read from the API split the time budget (CIS_BUDGET_MINUTES): each takes at most its share of what's
    # left, and what it doesn't use passes to the next
    from_api = [t for t in terms if t in (CURRENT_TERM, NEXT_TERM, *coming)]
    for term in terms:
        src = args.source if term in (CURRENT_TERM, NEXT_TERM) else "csv"
        share = len(from_api) - from_api.index(term) if term in from_api else 1
        crawler = None
        if term in coming and not cat_path(term).exists():
            # about 90 pages for a winter, more for a summer: slow enough for the feed that refuses the nightly
            # build's bursts (D11.3), and only inside the 3am to 7am Central read window (#10): outside it the first
            # request raises PastWindow
            left = course_explorer.read_seconds_left()
            src, crawler = "api", course_explorer.ApiCrawler(concurrency=1, refresh=True,
                                                             deadline=time.monotonic() + left)
        try:
            n, used = course_explorer.load_term(conn, term, subjects, src, cat_path(term),
                                                dates.get(f"course-catalog/data/{term}.csv", ""), crawler, share=share)
        except Exception as e:  # noqa: BLE001 - the coming winter and summer are extra: the site builds without them
            if term not in coming:
                raise
            log(f"  {term}: not loaded, not open this build ({type(e).__name__}: {e})")
            continue
        log(f"  {term}: {n} sections ({used})")
    conn.commit()

    if not args.fixtures:
        # each course's finalexam.xml at most weekly, inside the 3am to 7am Central window (#11)
        log("final exams (Course Explorer API)")
        for term in (CURRENT_TERM, NEXT_TERM):
            if term not in terms:
                continue
            try:
                log(f"  {course_explorer.load_finals(conn, term, subjects, read=args.source != 'csv')}")
            except Exception as e:  # noqa: BLE001 - final exams are extra: the site builds without them
                log(f"  {term}: final exams not read this build ({type(e).__name__}: {e})")
        conn.commit()

    log("phase 2: GPA")
    df = gpa.load_gpa_csv(gpa_path)
    if subjects:
        df = df[df["Subject"].isin(subjects)]
    # renumbered courses (#29): the old number's terms before the change count as the new course from here on
    rename = renumbered.Renamer(renumbered.load())
    df_as_taught = df  # before renumbering: who taught in a subject, for matching names (#12)
    df = renumbered.apply_gpa(df, rename)
    log(f"  {len(rename.links)} renumbered courses linked (data/renumbered.csv)")
    try:
        res = gpa.compute(df)
    except gpa.WithheldGradeData as e:
        log(str(e))
        conn.close()
        return 1
    gpa.store(conn, res)
    gpa.store_geneds(conn, gpa.load_geneds(gened_path))
    db.set_meta(conn, "gpa_window", f"{res.window[0]},{res.window[1]}")
    db.set_meta(conn, "gpa_recent", ",".join(res.recent))
    db.set_meta(conn, "gpa_snapshot", dates.get("gpa/uiuc-gpa-dataset.csv", ""))
    db.set_meta(conn, "geneds_snapshot", dates.get("geneds/gened-courses.csv", ""))
    log(f"  {len(res.course)} courses, {len(res.instructor_course)} instructor-course rows")
    conn.commit()

    log("phase 3: instructors + RMP")
    report = instructors.run(conn, gpa.matcher_frame(df_as_taught, df), rmp_enabled=not args.no_rmp,
                             tre_path=tre_path,
                             unmatched_path=DATA / "unmatched.csv", rmp_cache=RAW / "rmp")
    log(f"  {report}")
    conn.commit()

    log("phase 4: offerings + changes")
    log(f"  {offerings.run(conn, NEXT_TERM, rename)}")
    conn.commit()

    log("phase 5: exam format")
    log(f"  {exam_format.run(conn)}")
    conn.commit()

    log("phase 5b: course materials from Course Explorer text and course pages")
    live = [t for t in (CURRENT_TERM, NEXT_TERM) if t in terms]
    log(f"  {materials_text.run(conn, live, None if args.fixtures else materials_text.Fetcher())}")
    conn.commit()

    log("phase 6: building locations (OpenStreetMap)")
    if osm_path is not None:
        log(f"  {buildings.run(conn, osm_path, NEXT_TERM)}")
    else:
        conn.execute("DELETE FROM buildings")
        db.set_meta(conn, "buildings_osm_base", "")
    conn.commit()

    log("phase 6b: term dates (the Registrar's academic calendars)")
    dated = [CURRENT_TERM, NEXT_TERM, *coming]
    if args.fixtures:
        term_dates = registrar.from_fixtures(dated)
    else:
        with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=30, follow_redirects=True) as client:
            term_dates = registrar.run(client, dated)
    db.set_meta(conn, "term_dates", json.dumps(term_dates))
    log(f"  {', '.join(term_dates) or 'none'} read")
    conn.commit()

    log("phase 7: MTD bus timetable")
    log(f"  {transit.run(conn, gtfs_path, osm_path)}")
    conn.commit()

    if not args.skip_export:
        log("export JSON")
        log(f"  {export.run(conn, rename=rename)}")
    log("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())

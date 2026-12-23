import json

from pipeline import buildings, course_explorer, db, exam_format, export, gpa, instructors, offerings
from pipeline.config import FIXTURES
from pipeline.export import bundle_opts, bundles, credit_range
from tools import api_docs


def test_credit_range():
    assert credit_range("3 OR 4 hours.") == [3, 4]
    assert credit_range("1 TO 4 hours.") == [1, 4]
    assert credit_range("") == [0, 0]


def _sec(crn, comp, group, d, s, e):
    return {"crn": crn, "component": comp, "group": group, "meetings": [{"d": d, "s": s, "e": e}]}


def test_bundles_respect_groups():
    secs = [_sec("1", "primary", "A", 10, 600, 650), _sec("2", "DIS", "A", 4, 540, 590),
            _sec("3", "primary", "B", 10, 700, 750), _sec("4", "DIS", "B", 16, 480, 530)]
    bs = bundles(secs)
    assert sorted(tuple(s["crn"] for s in b) for b in bs) == [("1", "2"), ("3", "4")]
    # [earliest start, latest end, days, flags]; 4 = the builder makes it by default, 2 = with special sections too
    assert bundle_opts(secs) == [[480, 750, 26, 6], [540, 650, 14, 6]]


def test_bundle_opts_flags_special_and_untimed_sections():
    """What the gen-ed finder's "fits your times" check needs to agree with the schedule builder."""
    secs = [_sec("1", "primary", "A", 10, 600, 650),
            {**_sec("2", "primary", "B", 16, 480, 530), "special": "Unusual section code"},
            _sec("3", "primary", "C", 0, None, None)]
    assert bundle_opts(secs) == [[-1, -1, 0, 6], [480, 530, 16, 2], [600, 650, 10, 6]]


def test_export_end_to_end(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    for term in ("2026-fa", "2027-sp"):
        c, s = course_explorer.parse_catalog_csv(FIXTURES / "course-catalog" / f"{term}.csv")
        course_explorer.store(conn, term, c, s, "wade-course-catalog", "2026-10-30T00:00:00-05:00")
    df = gpa.load_gpa_csv(FIXTURES / "gpa" / "uiuc-gpa-dataset.csv")
    res = gpa.compute(df)
    gpa.store(conn, res)
    db.set_meta(conn, "gpa_recent", ",".join(res.recent))
    instructors.run(conn, df, False, tmp_path / "x.csv", tmp_path / "u.csv", tmp_path / "rmp")
    offerings.run(conn, "2027-sp")
    exam_format.run(conn)
    buildings.run(conn, FIXTURES / "osm" / "campus.json", "2027-sp")
    msg = export.run(conn, tmp_path / "out")
    assert "course files" in msg
    # every in-person meeting's building on the reference courses' pages has a location (#93)
    places = json.loads((tmp_path / "out" / "buildings.json").read_text(encoding="utf-8"))
    assert "OpenStreetMap" in places["credit"] and places["osm_base"]
    met = {m["b"] for c in ("CS/124", "STAT/107", "RHET/105") for s in json.loads(
        (tmp_path / "out" / "course" / f"{c}.json").read_text(encoding="utf-8"))["terms"]["2027-sp"]["sections"]
        for m in s["meetings"]}
    met -= {"", "Location Pending"}
    assert met and met <= set(places["buildings"])
    assert all({"name", "short", "lat", "lon"} <= set(p) for p in places["buildings"].values())
    cs = json.loads((tmp_path / "out" / "course" / "CS" / "124.json").read_text(encoding="utf-8"))
    assert cs["gpa"]["recent"] and cs["terms"]["2027-sp"]["sections"]
    # no GPA rows in the window (FERPA withholds its small sections, D2.5): no GPA anywhere, never a borrowed one (#192)
    rhet = json.loads((tmp_path / "out" / "course" / "RHET" / "105.json").read_text(encoding="utf-8"))
    assert rhet["gpa"] is None and rhet["terms"]["2027-sp"]["sections"]
    assert rhet["instructors"] and all(p["gpa"] is None for p in rhet["instructors"].values())
    rhet_search = next(c for c in json.loads((tmp_path / "out" / "search.json").read_text(encoding="utf-8"))["courses"]
                       if (c["s"], c["n"]) == ("RHET", "105"))
    assert rhet_search["gpa"] is None
    rhet_gened = [r for r in json.loads((tmp_path / "out" / "geneds.json").read_text(encoding="utf-8"))
                  if (r["s"], r["n"]) == ("RHET", "105")]
    assert rhet_gened and all(r["gpa"] is None and r["pctA"] is None for r in rhet_gened)
    # `onl` is 1 exactly when next term's offering has an online share, and missing otherwise
    for r in json.loads((tmp_path / "out" / "geneds.json").read_text(encoding="utf-8")):
        page_file = tmp_path / "out" / "course" / r["s"] / f"{r['n']}.json"
        hist = json.loads(page_file.read_text(encoding="utf-8"))["history"]
        online = any(h["term"] == "2027-sp" and (h["online_share"] or 0) > 0 for h in hist)
        assert r.get("onl") == (1 if online else None), (r["s"], r["n"])
    # each next-term lecturer's best-pick inputs in the lists match their course page (web/lib/rank.ts `DegreeProf`)
    for r in json.loads((tmp_path / "out" / "geneds.json").read_text(encoding="utf-8")):
        page = json.loads((tmp_path / "out" / "course" / r["s"] / f"{r['n']}.json").read_text(encoding="utf-8"))
        assert r["pctW"] == (page["gpa"]["pct"]["W"] if page["gpa"] else None)
        for p in r["profs"]:
            ins = page["instructors"][p["k"]]
            g = ins["gpa"]
            assert (p["a"], p["w"], p["t"]) == ((g["pct"]["A"], g["pct"]["W"], g["n_terms"]) if g else (None, None, 0))
            assert p["aw"] == ins["tre"]
    math = json.loads((tmp_path / "out" / "course" / "MATH" / "221.json").read_text(encoding="utf-8"))
    assert "2027-sp" not in math["terms"] and math["pattern"]["label"].startswith("Fall only")
    meta = json.loads((tmp_path / "out" / "meta.json").read_text(encoding="utf-8"))
    assert meta["next_term"] == "2027-sp" and meta["rmp_status"].startswith("unavailable")
    search = json.loads((tmp_path / "out" / "search.json").read_text(encoding="utf-8"))
    assert {"s": "CS", "n": "124"}.items() <= next(c for c in search["courses"] if c["n"] == "124").items()
    # when a course usually runs, for the four-year plan's warnings (#116): MATH 221 is fall only here
    assert next(c for c in search["courses"] if (c["s"], c["n"]) == ("MATH", "221"))["o"] == "f"
    crns = json.loads((tmp_path / "out" / "crns.json").read_text(encoding="utf-8"))
    assert list(crns)[0] == "2027-sp"  # next term first
    crn, row = next((k, v) for k, v in crns["2027-sp"].items() if v[:2] == ["CS", "124"])
    assert len(crn) == 5 and row[2] in {s["code"] for s in cs["terms"]["2027-sp"]["sections"]}
    assert meta["live_url"].endswith("/live.json")
    assert meta["format_version"] == export.DATA_FORMAT
    assert api_docs.check_dir(tmp_path / "out") == []  # every exported field is in docs/API.md


def test_open_summer_and_winter_sections_are_exported(tmp_path, monkeypatch):
    """#32: course files have sections for every open term, a course offered only in an open winter gets one, and
    search.json `nx` and `cu` keep meaning the next and current term."""
    from pipeline.tests.test_summer import course, section

    conn = db.connect(tmp_path / "t.db")
    for term in ("2026-fa", "2027-sp"):
        c, s = course_explorer.parse_catalog_csv(FIXTURES / "course-catalog" / f"{term}.csv")
        course_explorer.store(conn, term, c, s, "wade-course-catalog", "2026-10-30T00:00:00-05:00")
    for term, label in (("2027-wi", "Winter 2027"), ("2027-su", "Summer 2027")):
        conn.execute("INSERT INTO terms VALUES (?,?,?,?,?,?)", (term, int(term[:4]), label.split()[0].lower(), label,
                                                                 "cis-api", "2026-12-12T04:00:00-06:00"))
    course(conn, "2027-wi", "XYZW", "101", "Winter Only")
    section(conn, "2027-wi", "90001", "XYZW", "101", typ="ONL", pot="1")
    course(conn, "2027-su", "RHET", "105", "Principles of Writing")
    section(conn, "2027-su", "90002", "RHET", "105", typ="LCD", pot="S2")
    db.set_meta(conn, "term_dates", json.dumps({"2027-wi": {"end": "2027-01-15"}, "2027-su": {"end": "2027-08-05"},
                                                "2026-fa": {"end": "2026-12-09"}, "2027-sp": {"end": "2027-05-05"}}))
    monkeypatch.setattr(export, "SUMMER_TERM", "2027-su")
    monkeypatch.setattr(export, "WINTER_TERM", "2027-wi")
    export.run(conn, tmp_path / "out", today="2026-12-12")
    out = tmp_path / "out"
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    assert meta["open_terms"] == ["2027-wi", "2027-sp", "2027-su"]
    winter = json.loads((out / "course" / "XYZW" / "101.json").read_text(encoding="utf-8"))
    assert list(winter["terms"]) == ["2027-wi"] and winter["terms"]["2027-wi"]["sections"][0]["part"] == "1"
    rhet = json.loads((out / "course" / "RHET" / "105.json").read_text(encoding="utf-8"))
    assert rhet["terms"]["2027-su"]["label"] == "Summer 2027"
    assert [s["part"] for s in rhet["terms"]["2027-su"]["sections"]] == ["S2"]
    assert "2026-fa" in rhet["terms"]  # the current term stays, though it has ended
    found = {(c["s"], c["n"]): c for c in json.loads((out / "search.json").read_text(encoding="utf-8"))["courses"]}
    assert (found[("XYZW", "101")]["nx"], found[("XYZW", "101")]["cu"]) == (0, 0)
    assert found[("RHET", "105")]["nx"] == 1


def test_course_summary_has_each_lecturers_score_inputs():
    from pipeline.export import course_summary

    g = {"avg_gpa": 3.2, "recent_avg_gpa": 3.3, "students": 900, "recent_students": 400, "pct_A": 0.41, "pct_W": 0.03}
    nxt = {"sections": [{"component": "primary", "instructors": ["a|b", "new|x"]}],
           "n_primary": 1}
    gi = {"a|b": {"delta": 0.12, "students": 300, "recent": 3.4, "avg": 3.35, "n_terms": 7,
                  "pct": {"A": 0.5, "B": 0.3, "C": 0.1, "DF": 0.05, "W": 0.02}}}
    out = course_summary(g, nxt, {}, gi, lambda k, raw="": k, lambda k: None, {}, {"a|b": ["2025-fa Excellent"]})
    assert (out["pa"], out["pw"]) == (0.41, 0.03)
    a, new = out["profs"]
    assert (a["a"], a["w"], a["t"], a["aw"]) == (0.5, 0.02, 7, ["2025-fa Excellent"])
    # someone with no grade history: unknown shares, no terms, no awards (web/lib/score.ts counts them as about 1 term)
    assert (new["a"], new["w"], new["t"], new["aw"]) == (None, None, 0, [])


def test_score_priors():
    from pipeline.export import score_priors

    gpa_rows = [{"subject": "CS", "recent_avg_gpa": 3.0, "recent_students": 100},
                {"subject": "CS", "recent_avg_gpa": 4.0, "recent_students": 300},
                {"subject": "MATH", "recent_avg_gpa": 2.5, "recent_students": 100},
                {"subject": "ART", "recent_avg_gpa": None, "recent_students": 0}]
    rmp_rows = [{"num_ratings": 10, "avg_rating": 4.0, "avg_difficulty": 3.0, "would_take_again_pct": 80.0},
                {"num_ratings": 2, "avg_rating": 2.0, "avg_difficulty": 4.0, "would_take_again_pct": -1.0},
                {"num_ratings": 0, "avg_rating": 0.0, "avg_difficulty": 0.0, "would_take_again_pct": -1.0}]
    p = score_priors(gpa_rows, rmp_rows)
    assert p["subject_gpa"] == {"CS": 3.75, "MATH": 2.5}  # student-weighted; subjects without data left out
    assert p["campus_gpa"] == round((300 + 1200 + 250) / 500, 3)
    # profiles with no ratings don't count; RMP's -1 "no answer" for would-take-again is skipped
    assert p["rmp"] == {"quality": 3.0, "difficulty": 3.5, "would_take_again": 80.0, "n_instructors": 2}


def test_flag_special():
    from pipeline.export import flag_special

    def s(code, comp, group, text=""):
        return {"code": code, "component": comp, "group": group, "text": text, "special": ""}

    secs = [s("AL1", "primary", "A"), s("AD1", "DIS", "A"), s("WWC", "primary", "W"), s("AD@", "primary", "A"),
            s("", "primary", "A")]
    flag_special(secs)
    assert [bool(x["special"]) for x in secs] == [False, False, True, True, False]


def test_bundles_match_the_shared_parity_cases():
    """The web app has its own copy of this rule (web/lib/schedule.ts); both check fixtures/bundle-parity.json."""
    cases = json.loads((FIXTURES / "bundle-parity.json").read_text(encoding="utf-8"))["cases"]
    for case in cases:
        got = sorted(sorted(s["crn"] for s in b) for b in bundles(case["sections"], case.get("include_special", True)))
        assert got == sorted(sorted(b) for b in case["bundles"]), case["name"]


def test_rmp_on_course_pages(tmp_path):
    """Course pages show RMP for past instructors too, this course's reviews first (6 at most), and never a profile
    that doesn't fit the course's subject (#13: an Education professor's reviews on MATH 221)."""
    conn = db.connect(tmp_path / "t.db")
    for term in ("2026-fa", "2027-sp"):
        c, s = course_explorer.parse_catalog_csv(FIXTURES / "course-catalog" / f"{term}.csv")
        course_explorer.store(conn, term, c, s, "wade-course-catalog", "2026-10-30T00:00:00-05:00")
    df = gpa.load_gpa_csv(FIXTURES / "gpa" / "uiuc-gpa-dataset.csv")
    res = gpa.compute(df)
    gpa.store(conn, res)
    instructors.run(conn, df, False, tmp_path / "x.csv", tmp_path / "u.csv", tmp_path / "rmp")
    reviews = ([{"text": f"220 #{i}", "course": "MATH220", "date": f"2026-0{i + 1}-01"} for i in range(5)]
               + [{"text": f"221 #{i}", "course": "MATH 221", "date": f"2025-0{i + 1}-01"} for i in range(3)])
    rows = [("209729", "Kim", "Whittlesey", "Mathematics", reviews, "whittlesey|kim"),
            ("475290", "James", "Anderson", "Education", [{"text": "x", "course": "AFRO310", "date": ""}],
             "petrickova|sarka")]
    for rid, first, last, dept, revs, key in rows:
        conn.execute("INSERT INTO rmp VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (rid, first, last, dept, 4.5, 3.0, 90.0, 104, "[]", json.dumps(revs), "2026-11-16T00:00:00+00:00"))
        conn.execute("UPDATE instructors SET rmp_id=? WHERE instructor_key=?", (rid, key))
    export.run(conn, tmp_path / "out")
    math = json.loads((tmp_path / "out" / "course" / "MATH" / "221.json").read_text(encoding="utf-8"))
    kim = math["instructors"]["whittlesey|kim"]
    assert not kim["teaching"]  # grade history only: before, past instructors got no RMP at all
    assert [r["text"] for r in kim["rmp"]["reviews"]] == ["221 #0", "221 #1", "221 #2", "220 #0", "220 #1", "220 #2"]
    assert math["instructors"]["petrickova|sarka"]["rmp"] is None

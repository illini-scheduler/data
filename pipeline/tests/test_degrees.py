import json
import re
import sqlite3

import pytest
import yaml

from pipeline import db, degrees
from pipeline.degrees import CatalogCourse, DegreeError, parse_item, resolve, validate


def doc(**groups_and_more):
    base = {
        "id": "test-bs", "program": "Test, BS", "college": "Test College", "catalog_year": "2026-2027",
        "source": "https://catalog.illinois.edu/undergraduate/test/", "read_on": "2026-11-16",
        "groups": [{"id": "core", "name": "Core", "rule": "all", "courses": ["FIN 221"]}],
    }
    base.update(groups_and_more)
    return base


CATALOG = {
    "FIN 221": CatalogCourse("Corporate Finance", [3, 3], []),
    "FIN 300": CatalogCourse("Financial Markets", [3, 3], []),
    "FIN 411": CatalogCourse("Investment", [3, 3], []),
    "FIN 412": CatalogCourse("Options", [3, 3], []),
    "FIN 490": CatalogCourse("Special Topics", [1, 4], []),
    "FIN 494": CatalogCourse("Senior Research", [3, 3], []),
    "FIN 500": CatalogCourse("Graduate", [4, 4], []),
    "STAT 107": CatalogCourse("Data Science Discovery", [4, 4], ["QR2"]),
    "CS 107": CatalogCourse("Data Science Discovery", [4, 4], ["QR2"]),
    "MATH 221": CatalogCourse("Calculus I", [4, 4], ["QR1"]),
    "RHET 101": CatalogCourse("Principles of Writing", [4, 4], []),
    "RHET 102": CatalogCourse("Principles of Research", [4, 4], []),
    "HIST 100": CatalogCourse("Global History", [3, 3], ["HP", "NW"]),
}


def test_the_real_degree_files_are_valid():
    ds = degrees.load_all()
    assert ds and all(d.groups for d in ds)
    fds = next(d for d in ds if d.id == "finance-data-science")
    assert fds.source == "https://catalog.illinois.edu/undergraduate/bus/finance-data-science-bs/"
    assert {g.kind for g in fds.groups} == {"program", "gened"}
    assert fds.type == "major" and any(d.type == "minor" for d in ds)


def test_schema_errors_are_all_reported():
    bad = doc(extra=1, catalog_year="26-27", type="concentration", groups=[
        {"id": "a", "name": "A", "rule": "n_of", "courses": ["FIN 221"]},  # no n
        {"id": "a", "name": "Dup", "rule": "all", "courses": ["fin221"]},  # duplicate id, bad code
        {"id": "m", "name": "Manual", "rule": "manual"},  # no notes
        {"id": "h", "name": "Hours", "rule": "hours", "hours": 3, "from": ["FIN 499-400"], "not_with": ["zzz"]},
        {"id": "k", "name": "Kind", "rule": "all", "kind": "minor", "courses": ["FIN 221"], "colour": "red"},
    ])
    with pytest.raises(DegreeError) as e:
        validate(bad, "bad.yaml")
    msg = str(e.value)
    for expected in ["unknown key 'extra'", "catalog_year", "needs a whole number 'n'", "duplicate id",
                     "'fin221' is not a course code", "rule 'manual' needs 'notes'", "runs backwards",
                     "'not_with' must list other group ids", "'kind' must be one of", "unknown key 'colour'",
                     "'type' must be major, minor or certificate"]:
        assert expected in msg, expected


def test_double_counting_rules_need_a_quote_and_a_known_set():
    with pytest.raises(DegreeError) as e:
        validate(doc(double_counting=[{"allow": True, "between": ["program", "minors"], "source": "x"}]))
    assert "'between' must name two kinds or exclusive sets" in str(e.value)
    assert "needs the 'quote'" in str(e.value)


def test_approved_for_lists_gen_ed_codes_and_goes_with_between():
    rule = {"allow": True, "between": ["gened", "gened"], "approved_for": ["ACP", "QR2"],
            "quote": "Exceptions are the Advanced Composition, Quantitative Reasoning II, and the Cultural Studies",
            "source": "https://gened.illinois.edu/faculty-staff/details-criteria/"}
    assert validate(doc(double_counting=[rule])).double_counting[0]["approved_for"] == ["ACP", "QR2"]
    for bad in [{**rule, "approved_for": ["WRITING"]}, {**rule, "approved_for": []},
                {k: v for k, v in rule.items() if k != "between"} | {"within": "x"}]:
        with pytest.raises(DegreeError) as e:
            validate(doc(double_counting=[bad]))
        assert "'approved_for' goes with 'between' and lists gen-ed codes" in str(e.value)


def test_alternatives_and_sequences():
    assert parse_item("MATH 221") == [["MATH 221"]]
    assert parse_item("RHET 101 + RHET 102") == [["RHET 101", "RHET 102"]]
    assert parse_item(["STAT 107", "CS 107"]) == [["STAT 107"], ["CS 107"]]
    d = validate(doc(groups=[{"id": "comp", "name": "Comp I", "rule": "n_of", "n": 1,
                              "courses": ["RHET 105", "RHET 101 + RHET 102"]}]))
    assert d.groups[0].items == [[["RHET 105"]], [["RHET 101", "RHET 102"]]]
    with pytest.raises(DegreeError):
        validate(doc(groups=[{"id": "x", "name": "X", "rule": "n_of", "n": 3, "courses": ["FIN 221", "FIN 300"]}]))


def test_pattern_range_with_exclusions_and_caps():
    d = validate(doc(groups=[{"id": "fin400", "name": "FIN 400s", "rule": "hours", "hours": 12, "from": ["FIN 400-499"],
                              "exclude": ["FIN 494"], "max_hours": {"FIN 490": 3}}]))
    eligible = resolve(d, CATALOG)
    assert eligible["fin400"] == ["FIN 411", "FIN 412", "FIN 490"]  # 494 excluded, 300 and 500 out of range
    assert d.groups[0].max_hours == {"FIN 490": 3.0}


def test_a_course_listed_in_two_groups():
    d = validate(doc(groups=[
        {"id": "ds", "name": "Data science", "rule": "all", "courses": [["STAT 107", "CS 107"]]},
        {"id": "qr", "name": "QR", "kind": "gened", "rule": "n_of", "n": 2, "from": ["gened:QR1", "gened:QR2"],
         "min_from": {"gened:QR1": 1}},
    ], double_counting=[{"allow": True, "between": ["program", "gened"], "quote": "Some Gen Ed requirements may be met",
                         "source": "https://catalog.illinois.edu/x"}]))
    eligible = resolve(d, CATALOG)
    assert "STAT 107" in eligible["qr"] and ["STAT 107"] in d.groups[0].items[0]
    assert d.groups[1].min_from == {"gened:QR1": 1}


def test_unknown_course_codes_are_logged_not_fatal():
    d = validate(doc(groups=[{"id": "core", "name": "Core", "rule": "all", "courses": ["FIN 221", "ZZZ 999"]}]))
    resolve(d, CATALOG)
    assert d.unknown == ["ZZZ 999"]


def test_export_writes_index_and_program(tmp_path):
    (tmp_path / "deg").mkdir()
    (tmp_path / "deg" / "test-bs.yaml").write_text(yaml.safe_dump(doc(groups=[
        {"id": "core", "name": "Core", "rule": "all", "courses": ["FIN 221", "ZZZ 999"]},
        {"id": "hum", "name": "Humanities", "kind": "gened", "rule": "hours", "hours": 6, "from": ["gened:HP"]},
    ])), encoding="utf-8")
    conn = db.connect(tmp_path / "t.db")
    ins = "INSERT INTO courses VALUES (?,?,?,?,?,'',?,'','','','')"
    conn.execute(ins, ("2027-sp", "FIN", "221", "Corporate Finance", "3 hours.", ""))
    conn.execute(ins, ("2027-sp", "HIST", "100", "Global History", "3 hours.", "HP NW"))
    msg = degrees.export(conn, tmp_path / "out", {"FIN 221": {"gpa": 3.1, "gn": 900, "nx": 1, "profs": []}},
                         directory=tmp_path / "deg")
    assert "1 degree file" in msg and "1 with unknown codes" in msg
    index = json.loads((tmp_path / "out" / "degrees" / "index.json").read_text(encoding="utf-8"))
    assert index == [{"id": "test-bs", "type": "major", "program": "Test, BS", "college": "Test College",
                      "catalog_year": "2026-2027",
                      "not_open_to": [],
                      "groups": 2, "generated": ""}]
    out = json.loads((tmp_path / "out" / "degrees" / "test-bs.json").read_text(encoding="utf-8"))
    assert out["unknown"] == ["ZZZ 999"]
    assert out["courses"]["FIN 221"]["gpa"] == 3.1 and out["courses"]["FIN 221"]["page"] is True
    # gen-ed courses live once, in the shared file; the page fills gen-ed groups' options from it
    shared = json.loads((tmp_path / "out" / "degrees" / "gened-courses.json").read_text(encoding="utf-8"))
    assert out["groups"][1]["eligible"] == [] and "HIST 100" not in out["courses"]
    assert shared["HIST 100"]["g"] == ["HP", "NW"]
    conn.close()


def test_catalog_uses_each_courses_latest_term(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    ins = "INSERT INTO courses VALUES (?,?,?,?,?,'',?,'','','','')"
    conn.execute(ins, ("2025-fa", "CS", "107", "Old title", "3 hours.", ""))
    conn.execute(ins, ("2027-sp", "CS", "107", "Data Science Discovery", "4 hours.", "QR2"))
    cat = degrees.catalog_from_db(conn)
    assert cat["CS 107"].title == "Data Science Discovery" and cat["CS 107"].credits == [4, 4]
    assert isinstance(conn, sqlite3.Connection)
    conn.close()


def test_major_overlap_rules_are_checked_and_exported(tmp_path):
    rule = {"distinct_hours": 6, "min_level": 300, "minors_too": True, "quote": "At least six hours ... distinct",
            "source": "https://catalog.illinois.edu/undergraduate/test/"}
    d = validate(doc(id="test-minor", type="minor", major_overlap=[rule]))
    assert d.major_overlap == [rule]
    with pytest.raises(DegreeError) as e:
        validate(doc(major_overlap=[rule]))  # a major
    assert "'major_overlap' is for minors" in str(e.value)
    with pytest.raises(DegreeError) as e:
        validate(doc(id="test-minor", type="minor", major_overlap=[
            {"distinct_hours": 6, "distinct_courses": 2, "min_level": 350, "from": ["ANSC 3xx"], "exclude": ["bad"],
             "minors_too": "yes", "why": "?"},
        ]))
    msg = str(e.value)
    for part in ("exactly one of 'distinct_hours' or 'distinct_courses'", "'min_level' is 100",
                 "'from' lists course ranges", "'exclude' lists course codes", "'minors_too' is true or false",
                 "unknown key 'why'", "needs the 'quote'"):
        assert part in msg
    assert degrees.to_json(d, {}, {})["major_overlap"] == [rule]


def test_not_open_rules_need_known_program_ids_and_catalog_text():
    rule = {"majors": ["advertising-bs"], "quote": "The minor is not open to this major.",
            "source": "https://catalog.illinois.edu/undergraduate/media/minors/advertising/"}
    minor = validate(doc(id="test-minor", type="minor", not_open_to=[rule]))
    assert minor.not_open_to == [rule]
    assert degrees.to_json(minor, {}, {})["not_open_to"] == [rule]
    for bad in [
        {**rule, "majors": ["unknown-program"]},
        {k: v for k, v in rule.items() if k != "quote"},
        {k: v for k, v in rule.items() if k != "majors"} | {"colleges": ["Unknown College"]},
        {k: v for k, v in rule.items() if k != "majors"} | {"only_majors": ["unknown-program"]},
        {k: v for k, v in rule.items() if k != "majors"} | {"only_colleges": []},
        {k: v for k, v in rule.items() if k != "majors"},
    ]:
        with pytest.raises(DegreeError):
            validate(doc(id="test-minor", type="minor", not_open_to=[bad]))
    with pytest.raises(DegreeError, match="is for minors and certificates"):
        validate(doc(not_open_to=[rule]))
    # "open only to" rules (#230): International Business is closed to everyone outside Gies
    only = {"only_colleges": ["Gies College of Business"], "quote": rule["quote"], "source": rule["source"]}
    assert validate(doc(id="test-minor", type="minor", not_open_to=[only])).not_open_to == [only]


def test_encoded_minor_eligibility_rules_are_source_backed():
    rules = {}
    for path in degrees.DEGREES_DIR.glob("*-minor.yaml"):
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if raw.get("not_open_to"):
            rules[raw["id"]] = raw["not_open_to"]
    assert set(rules) == {
        "advertising-minor", "biomolecular-engineering-minor", "business-non-business-minor", "dance-minor",
        "data-science-minor", "economics-minor", "environmental-economics-law-minor",
        "food-agribusiness-management-minor", "horticulture-minor", "international-business-minor",
        "media-minor", "statistics-minor", "wildlife-fisheries-conservation-minor",
        # added from the #230 sweep of every minor page (DECISIONS.md D55)
        "business-analytics-minor", "chemistry-minor", "computer-science-minor",
        "electrical-computer-engineering-minor",
        "journalism-minor", "kinesiology-minor", "leadership-studies-minor",
        "musical-theatre-performing-artists-minor",
        "natural-resource-conservation-minor", "political-civic-leadership-minor", "public-health-minor",
    }
    for rules_for_minor in rules.values():
        for rule in rules_for_minor:
            assert any(rule.get(k) for k in degrees.NOT_OPEN_LISTS)
            assert rule["quote"].strip()
            assert rule["source"].startswith("https://")


def test_minor_overlap_rules_in_the_data_quote_their_own_page():
    # #112: 30 minors' catalog pages ask for coursework distinct from the major (DECISIONS D43, D47)
    files = sorted(degrees.DEGREES_DIR.glob("*-minor.yaml"))
    with_rules = {}
    for f in files:
        d = yaml.safe_load(f.read_text(encoding="utf-8"))
        for r in d.get("major_overlap") or []:
            assert r["source"] == d["source"], f.name
            assert re.search(r"distinct|not used in any other", r["quote"]), f.name
            assert re.search(r"major", r["quote"]), f.name
            with_rules[d["id"]] = r
    assert len(with_rules) == 30
    # "six hours of advanced ... and six hours ... must be distinct": the distinct hours needn't be advanced
    assert "min_level" not in with_rules["dance-minor"]
    assert with_rules["agricultural-consumer-environmental-sciences-minor"]["min_level"] == 400
    assert with_rules["public-relations-minor"].get("minors_too") is not True  # "distinct from ... their major"


def test_a_rules_courses_go_with_between_and_are_codes():
    rule = {"allow": True, "between": ["program", "gened"], "courses": ["FIN 221"], "quote": "q", "source": "https://x"}
    assert validate(doc(double_counting=[rule])).double_counting[0]["courses"] == ["FIN 221"]
    for bad in ([], ["fin221"], "FIN 221"):
        with pytest.raises(DegreeError, match="'courses' goes with 'between'"):
            validate(doc(double_counting=[{**rule, "courses": bad}]))


def test_civil_engineering_fields():
    """Each primary and secondary field has its own name, for the checklist's two pickers (data#21)."""
    d = next(x for x in degrees.load_all() if x.id == "civil-engineering-bs")
    names = {g.name for g in d.groups}
    assert sum(n.endswith(" Primary") for n in names) == 10
    assert sum(n.endswith(" Secondary") for n in names) == 17
    assert "The General Civil Engineering Option Track" in names
    # every primary field has its three parts: science elective, core courses, technical courses
    for n in (n for n in names if n.endswith(" Primary")):
        assert len({g.section for g in d.groups if g.name == n}) == 3

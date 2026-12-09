import warnings

import pytest

from pipeline import db
from pipeline.config import FIXTURES
from pipeline.course_explorer import (
    Meeting,
    Section,
    assign_links,
    extract_prereq,
    parse_catalog_csv,
    parse_course_xml,
    parse_gened,
    parse_index_xml,
    store,
)

CSV = FIXTURES / "course-catalog"
XML = FIXTURES / "course-explorer"
REF = [("2027-sp", "CS", "124"), ("2026-fa", "MATH", "221"), ("2027-sp", "STAT", "107"), ("2027-sp", "RHET", "105")]
LECTURE_TYPES = {"LEC", "LCD", "OLC", "OLD"}


def _course(term, subj, num):
    courses, sections = parse_catalog_csv(CSV / f"{term}.csv", {subj})
    c = next(c for c in courses if c.number == num)
    return c, [s for s in sections if s.number == num]


@pytest.mark.parametrize("term,subj,num", REF)
def test_csv_fixture_parses_without_warnings(term, subj, num):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        c, secs = _course(term, subj, num)
    assert c.title and secs
    assert all(s.crn.isdigit() for s in secs)
    for s in secs:
        for m in s.meetings:
            assert (m.start is None) == (m.end is None)
            if m.start is not None:
                assert m.start < m.end


@pytest.mark.parametrize("term,subj,num", REF)
def test_real_xml_matches_the_csv(term, subj, num):
    """The saved Course Explorer XML (`mode=detail`, fixtures/README.md) against Wade's CSV for the same term: same
    course, and every section both have (same CRN and code) has the same times, types and links. The CSV snapshot is
    older and the mirror lags the API, so a few sections can be on one side only (RHET 105 lost and renumbered some
    between 2026-11-04 and 2026-12-04), but at least 85% must be on both; and the XML may name an instructor or a
    room where the CSV still had none ("Location Pending"); an instructor the CSV does name must match, and a room in
    all but 5% of the sections (RHET 105 moved 2 of 94)."""
    course, secs = parse_course_xml((XML / f"{term}_{subj}{num}_detail.xml").read_bytes())
    c2, secs2 = _course(term, subj, num)
    assert (course.term, course.subject, course.number, course.title) == (c2.term, c2.subject, c2.number, c2.title)
    assert course.gened_codes == c2.gened_codes
    old = {(s.crn, s.section_code): s for s in secs2}
    both = [s for s in secs if (s.crn, s.section_code) in old]
    assert len(both) >= 0.85 * max(len(secs), len(secs2))
    key = lambda s: (s.crn, s.section_code, s.type, s.link_group, s.component,  # noqa: E731
                     [(m.start, m.end, m.days) for m in s.meetings])
    for s in both:
        assert key(s) == key(old[(s.crn, s.section_code)]), s.crn
        if old[(s.crn, s.section_code)].instructors:
            assert s.instructors == old[(s.crn, s.section_code)].instructors, s.crn
    when = lambda m: (m.start or -1, m.end or -1, m.days)  # noqa: E731
    moved = [s.crn for s in both
             if any(m2.building not in ("", "Location Pending") and m.building != m2.building
                    for m, m2 in zip(sorted(s.meetings, key=when),
                                     sorted(old[(s.crn, s.section_code)].meetings, key=when), strict=True))]
    assert len(moved) <= 0.05 * len(both), moved  # a room can change in the month between the snapshots
    assert any(s.instructors for s in secs)


def test_cs124_has_lecture_and_crns():
    for term in ("2026-fa", "2027-sp"):
        _, secs = _course(term, "CS", "124")
        assert any(s.type in LECTURE_TYPES for s in secs), term
        assert all(s.crn for s in secs)


def test_cs124_spring_links_lecture_with_discussions():
    _, secs = _course("2027-sp", "CS", "124")
    al1 = next(s for s in secs if s.section_code == "AL1")
    ayf = next(s for s in secs if s.section_code == "AYF")
    assert al1.component == "primary" and ayf.component == "DIS"
    assert al1.link_group == ayf.link_group == "A"


def test_cs124_notes_keep_the_major_restrictions():
    """Course Explorer puts major and cohort restrictions in sectionCappArea, apart from sectionNotes; the site reads
    both from a section's text (web/lib/restrictions.ts)."""
    _, secs = parse_course_xml((XML / "2027-sp_CS124_detail.xml").read_bytes())
    by_code = {s.section_code: s for s in secs}
    assert by_code["AL1"].section_notes == ("Restricted to Undergrad - Urbana-Champaign. "
                                            "Restricted to CS and blended CS majors students.")
    assert by_code["AL2"].section_notes.endswith("Not intended for CS and blended CS majors students.")


def test_stat107_any_lecture_any_lab():
    _, secs = _course("2027-sp", "STAT", "107")
    assert {s.link_group for s in secs} == {"*"}
    assert {s.component for s in secs} == {"primary", "LBD"}


def test_rhet105_every_section_standalone():
    _, secs = _course("2027-sp", "RHET", "105")
    assert {s.component for s in secs} == {"primary"}


def test_multi_meeting_crn_is_one_section():
    _, secs = _course("2026-fa", "CS", "124")
    wwc = [s for s in secs if s.section_code == "WWC"]
    assert len(wwc) == 1 and len(wwc[0].meetings) == 3


def _sec(code, typ, crn):
    return Section("2027-sp", crn, "X", "1", code, "1", "A", "", meetings=[Meeting(typ, typ, 540, 590, 1, "", "", [])])


def test_assign_links_group_rule():
    secs = [_sec("AL1", "LEC", "1"), _sec("AD1", "DIS", "2"), _sec("BL1", "LEC", "3"), _sec("BD1", "DIS", "4")]
    assign_links(secs)
    assert [s.link_group for s in secs] == ["A", "A", "B", "B"]


def test_assign_links_only_secondary_means_standalone():
    secs = [_sec("AB1", "LAB", "1"), _sec("AB2", "LAB", "2")]
    assign_links(secs)
    assert {s.component for s in secs} == {"primary"}


def test_gened_parsing():
    assert parse_gened("Humanities - Hist & Phil, and Cultural Studies - Non-West course.") == ["NW", "HP"]
    assert parse_gened("Quantitative Reasoning II course.") == ["QR2"]
    assert parse_gened("Quantitative Reasoning I course.") == ["QR1"]
    assert parse_gened("") == []


def test_prereq():
    assert extract_prereq("Credit is not given for both. Prerequisite: MATH 112.") == "MATH 112."
    assert extract_prereq("", "No prereq here") == ""


def test_schedule_index():
    subs = parse_index_xml((XML / "schedule_2027_spring.xml").read_bytes(), "subject")
    assert ("CS", "Computer Science") in subs


def test_store_roundtrip(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    courses, sections = parse_catalog_csv(CSV / "2027-sp.csv")
    n = store(conn, "2027-sp", courses, sections, "wade-course-catalog", "2026-10-30T00:00:00")
    assert n == len(sections) > 50
    assert conn.execute("SELECT COUNT(*) FROM sections WHERE start_time > end_time").fetchone()[0] == 0
    row = conn.execute("SELECT * FROM courses WHERE subject='CS' AND number='124'").fetchone()
    assert row["gened_codes"] == "QR1" and "MATH 112" in row["prereq_text"]


def test_html_entities_decoded():
    import io
    header = ("Year,Term,YearTerm,Subject,Number,Name,Description,Credit Hours,Section Info,Degree Attributes,"
              "Schedule Information,CRN,Section,Status Code,Part of Term,Section Title,Section Credit Hours,"
              "Section Status,Enrollment Status,Type,Type Code,Start Time,End Time,Days of Week,Room,Building,"
              "Instructors")
    row = ('2027,spring,2027-sp,REL,208,Cultures &amp; Literatures,A &amp; B,3 hours.,,,,1,A,A,1,,,A,,Lecture,LEC,'
           '09:00AM,09:50AM,MWF,1,Hall,"X, Y"')
    courses, _ = parse_catalog_csv(io.StringIO(header + "\n" + row + "\n"))
    assert courses[0].title == "Cultures & Literatures" and courses[0].description == "A & B"


def test_api_crawler_retries_caches_and_404(tmp_path):
    import asyncio

    import httpx

    from pipeline.course_explorer import ApiCrawler

    calls = {"n": 0}
    body = (XML / "2027-sp_CS124_detail.xml").read_bytes()

    def handler(request):
        calls["n"] += 1
        if "MATH/221" in request.url.path:
            return httpx.Response(404)
        if calls["n"] == 1:
            raise httpx.ConnectError("flaky")
        return httpx.Response(200, content=body)

    async def go():
        crawler = ApiCrawler(cache_dir=tmp_path)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            import pipeline.course_explorer as ce
            orig = ce.asyncio.sleep
            ce.asyncio.sleep = lambda *_: orig(0)  # type: ignore[assignment]  # no real backoff in tests
            try:
                a = await crawler.get(client, "schedule/2027/spring/CS/124.xml?mode=detail")
                b = await crawler.get(client, "schedule/2027/spring/CS/124.xml?mode=detail")
                with pytest.raises(FileNotFoundError):
                    await crawler.get(client, "schedule/2027/spring/MATH/221.xml?mode=detail")
            finally:
                ce.asyncio.sleep = orig
            return a, b

    a, b = asyncio.run(go())
    assert a == b == body
    assert calls["n"] == 3  # 1 failure + 1 success, then cached; plus the 404
    course, secs = parse_course_xml(a)
    assert course.number == "124" and secs


def test_crawl_tolerates_a_few_failed_course_pages(tmp_path, monkeypatch):
    import asyncio

    import httpx

    import pipeline.course_explorer as ce

    cs124 = (XML / "2027-sp_CS124_detail.xml").read_bytes()
    term_xml = (XML / "schedule_2027_spring.xml").read_bytes()
    subj = (b'<ns2:subject xmlns:ns2="http://rest.cis.illinois.edu" id="CS"><courses>'
            b'<course id="124">x</course><course id="999">y</course></courses></ns2:subject>')

    def handler(request):
        p = request.url.path
        if p.endswith("/2027/spring.xml"):
            return httpx.Response(200, content=term_xml)
        if p.endswith("/spring/CS.xml"):
            return httpx.Response(200, content=subj)
        if p.endswith("/STAT.xml"):
            stat = subj.replace(b'id="CS"', b'id="STAT"').replace(b'<course id="124">x</course>', b"")
            return httpx.Response(200, content=stat)
        if "CS/124" in p:
            return httpx.Response(200, content=cs124)
        return httpx.Response(500)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    orig_sleep = ce.asyncio.sleep
    monkeypatch.setattr(ce.asyncio, "sleep", lambda *_: orig_sleep(0))
    crawler = ce.ApiCrawler(cache_dir=tmp_path)
    courses, secs, names = asyncio.run(crawler.crawl_term("2027-sp", {"CS", "STAT"}))
    assert [c.number for c in courses] == ["124"] and secs
    assert sorted(crawler.failed) == [("CS", "999"), ("STAT", "999")]


def test_crawl_stops_early_when_most_pages_are_still_generating(tmp_path, monkeypatch):
    import asyncio

    import httpx

    import pipeline.course_explorer as ce

    term_xml = (XML / "schedule_2027_spring.xml").read_bytes()
    courses = b"".join(b'<course id="%d">x</course>' % (100 + i) for i in range(40))
    head = b'<ns2:subject xmlns:ns2="http://rest.cis.illinois.edu" id="CS"><courses>'
    subj = head + courses + b"</courses></ns2:subject>"
    calls = {"course": 0}

    def handler(request):
        p = request.url.path
        if p.endswith("/2027/spring.xml"):
            return httpx.Response(200, content=term_xml)
        if p.endswith("/spring/CS.xml") or p.endswith("/spring/STAT.xml"):
            return httpx.Response(200, content=subj)
        calls["course"] += 1
        return httpx.Response(202)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    orig_sleep = ce.asyncio.sleep
    monkeypatch.setattr(ce.asyncio, "sleep", lambda *_: orig_sleep(0))
    with pytest.raises(RuntimeError, match="not ready"):
        asyncio.run(ce.ApiCrawler(cache_dir=tmp_path).crawl_term("2027-sp", {"CS"}))
    assert calls["course"] <= 60 * 8  # only the probe was attempted, not all 40+ pages x retries beyond it


def test_a_run_of_202s_pauses_every_request_and_a_200_starts_over():
    import pipeline.course_explorer as ce

    crawler = ce.ApiCrawler()
    for _ in range(ce.BUSY_STREAK * 3):  # during the probe: no pause, as before
        crawler._answer(202)
    assert crawler.busy_pauses == 0 and crawler.paused == 0
    crawler.patient = True
    crawler._answer(200)
    for _ in range(ce.BUSY_STREAK - 1):
        crawler._answer(202)
    assert crawler.busy_pauses == 0
    crawler._answer(202)
    assert crawler.busy_pauses == 1 and crawler.paused == pytest.approx(ce.BUSY_PAUSE, abs=1)
    for _ in range(ce.BUSY_STREAK * 6):  # doubling, up to BUSY_PAUSE_MAX
        crawler._answer(202)
    assert crawler._busy_pause == ce.BUSY_PAUSE_MAX
    crawler._answer(200)
    assert crawler._busy == 0 and crawler._busy_pause == ce.BUSY_PAUSE


def test_crawl_pauses_on_a_run_of_202s_and_reads_on_when_they_stop(tmp_path, monkeypatch):
    """2026-12-08: every page answered 202 after the first ~560. Here they stop after 150 answers, and every page is
    still read, with the crawl paused instead of asking again 4 times a second."""
    import asyncio

    import httpx

    import pipeline.course_explorer as ce

    cs124 = (XML / "2027-sp_CS124_detail.xml").read_bytes()
    term_xml = (XML / "schedule_2027_spring.xml").read_bytes()
    head = b'<ns2:subject xmlns:ns2="http://rest.cis.illinois.edu" id="CS"><courses>'
    subj = head + b"".join(b'<course id="%d">x</course>' % (100 + i) for i in range(160)) + b"</courses></ns2:subject>"
    calls = {"course": 0, "202": 0}

    def handler(request):
        p = request.url.path
        if p.endswith("/2027/spring.xml"):
            return httpx.Response(200, content=term_xml)
        if p.endswith("/spring/CS.xml"):
            return httpx.Response(200, content=subj)
        if p.endswith("/spring/STAT.xml"):
            return httpx.Response(200, content=head + b"</courses></ns2:subject>")
        calls["course"] += 1
        if calls["course"] > 70 and calls["202"] < 150:  # after the probe and a few more, a run of 202s
            calls["202"] += 1
            return httpx.Response(202)
        return httpx.Response(200, content=cs124)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    orig_sleep = ce.asyncio.sleep
    monkeypatch.setattr(ce.asyncio, "sleep", lambda *_: orig_sleep(0))
    crawler = ce.ApiCrawler(cache_dir=tmp_path)
    courses, secs, names = asyncio.run(crawler.crawl_term("2027-sp", {"CS", "STAT"}))
    assert len(courses) == 160 and not crawler.failed and not crawler.unread
    assert crawler.busy_pauses >= 3  # 150 in a row: a pause every 40


# mode=cascade (one request per subject). These tests build answers from the real mode=detail fixtures in the shape
# cisapi.xsd gives (SubjectType > cascadingCourses > cascadingCourse, a CourseType), so they can be edited; the real
# STAT answer (2027-sp_STAT_cascade.xml) is checked below. On 2026-12-08, 9 courses in CS, STAT and RHET read both
# ways were the same, and each subject's cascade had every course its course list did.
def _as_cascade(subject, name, *details, edit=None, compact_id=False):
    import copy

    from lxml import etree

    ns = "http://rest.cis.illinois.edu"
    first = etree.fromstring((XML / details[0]).read_bytes())
    root = etree.Element(f"{{{ns}}}subject", nsmap={"ns2": ns}, id=subject)
    parents = etree.SubElement(root, "parents")
    for el in first.xpath("./*[local-name()='parents']/*[local-name()!='subject']"):
        parents.append(copy.deepcopy(el))
    etree.SubElement(root, "label").text = name
    box = etree.SubElement(root, "cascadingCourses")
    for f in details:
        c = etree.fromstring((XML / f).read_bytes())
        ident = c.get("id").replace(" ", "") if compact_id else c.get("id")
        cc = etree.SubElement(box, "cascadingCourse", id=ident, href=c.get("href"))
        for child in c:
            if etree.QName(child).localname != "parents":
                cc.append(copy.deepcopy(child))
    out = etree.tostring(root, xml_declaration=True, encoding="UTF-8")
    return edit(out) if edit else out


def test_cascade_reads_each_course_as_mode_detail_does():
    from pipeline.course_explorer import _differs, parse_subject_cascade

    detail = parse_course_xml((XML / "2027-sp_STAT107_detail.xml").read_bytes())
    for compact in (False, True):  # "STAT 107" as the API sends it, "STAT107" as the spec's example
        [got] = parse_subject_cascade(_as_cascade("STAT", "Statistics", "2027-sp_STAT107_detail.xml",
                                                  compact_id=compact))
        assert got[0].number == "107" and got[0].subject_name == "Statistics" and got[1]
        assert _differs(got, detail) == ""
    moved = parse_subject_cascade(_as_cascade("STAT", "Statistics", "2027-sp_STAT107_detail.xml",
                                              edit=lambda b: b.replace(b"<roomNumber>", b"<roomNumber>9", 1)))[0]
    assert _differs(moved, detail).startswith("CRN ")


def _cascade_handler(calls, cascade, details):
    """Mock Course Explorer: the Spring 2027 term index, `cascade` {subject: bytes or status}, `details`
    {(subject, number): fixture}, and each subject's course list for the per-course read."""
    import httpx

    term_xml = (XML / "schedule_2027_spring.xml").read_bytes()

    def handler(request):
        p, mode = request.url.path, request.url.params.get("mode")
        calls.append((p.split("/explorer/")[-1], mode))
        parts = p.removesuffix(".xml").split("/")
        if p.endswith("/2027/spring.xml"):
            return httpx.Response(200, content=term_xml)
        if len(parts) >= 2 and parts[-2] == "spring":  # a subject
            subj = parts[-1]
            if mode == "cascade":
                answer = cascade.get(subj, 404)
                return httpx.Response(answer) if isinstance(answer, int) else httpx.Response(200, content=answer)
            nums = [n for s, n in details if s == subj]
            body = (b'<ns2:subject xmlns:ns2="http://rest.cis.illinois.edu" id="%s"><courses>' % subj.encode()
                    + b"".join(b'<course id="%s">x</course>' % n.encode() for n in nums) + b"</courses></ns2:subject>")
            return httpx.Response(200, content=body)
        key = (parts[-2], parts[-1])
        if key in details:
            return httpx.Response(200, content=(XML / details[key]).read_bytes())
        return httpx.Response(404)

    return handler


def _run_crawl(tmp_path, monkeypatch, handler, subjects):
    import asyncio

    import httpx

    import pipeline.course_explorer as ce

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    orig_sleep = ce.asyncio.sleep
    monkeypatch.setattr(ce.asyncio, "sleep", lambda *_: orig_sleep(0))
    crawler = ce.ApiCrawler(cache_dir=tmp_path, mode="cascade")
    courses, secs, names = asyncio.run(crawler.crawl_term("2027-sp", subjects))
    return crawler, courses, secs


DETAILS = {("CS", "124"): "2027-sp_CS124_detail.xml", ("STAT", "107"): "2027-sp_STAT107_detail.xml",
           ("RHET", "105"): "2027-sp_RHET105_detail.xml"}


def test_crawl_by_subject_checks_each_against_mode_detail(tmp_path, monkeypatch):
    calls = []
    cascade = {"CS": _as_cascade("CS", "Computer Science", DETAILS[("CS", "124")]),
               "STAT": _as_cascade("STAT", "Statistics", DETAILS[("STAT", "107")])}
    crawler, courses, secs = _run_crawl(tmp_path, monkeypatch, _cascade_handler(calls, cascade, DETAILS),
                                        {"CS", "STAT"})
    assert sorted((c.subject, c.number) for c in courses) == [("CS", "124"), ("STAT", "107")] and secs
    assert not crawler.failed and not crawler.unread
    # the term index, one answer per subject, and one course per subject read again to check it: no course lists
    assert len(calls) == 5 and not [c for c in calls if c[1] is None and c[0].count("/") == 3]


def test_a_subject_that_differs_or_fails_is_read_course_by_course(tmp_path, monkeypatch):
    calls = []
    moved = _as_cascade("CS", "Computer Science", DETAILS[("CS", "124")],
                        edit=lambda b: b.replace(b"<roomNumber>", b"<roomNumber>9", 1))
    cascade = {"CS": moved, "STAT": 202, "RHET": _as_cascade("RHET", "Rhetoric", DETAILS[("RHET", "105")])}
    crawler, courses, secs = _run_crawl(tmp_path, monkeypatch, _cascade_handler(calls, cascade, DETAILS),
                                        {"CS", "STAT", "RHET"})
    assert sorted((c.subject, c.number) for c in courses) == [("CS", "124"), ("RHET", "105"), ("STAT", "107")]
    real = {x.crn: x for x in parse_course_xml((XML / DETAILS[("CS", "124")]).read_bytes())[1]}
    assert all(x == real[x.crn] for x in secs if x.subject == "CS")  # CS from mode=detail, not the cascade
    assert not crawler.failed and not crawler.unread
    assert ("schedule/2027/spring/CS.xml", None) in calls and ("schedule/2027/spring/STAT.xml", None) in calls


def test_when_most_subjects_differ_the_whole_term_is_read_course_by_course(tmp_path, monkeypatch, capsys):
    calls = []
    edit = lambda b: b.replace(b"<roomNumber>", b"<roomNumber>9", 1)  # noqa: E731
    cascade = {s: _as_cascade(s, s, DETAILS[k], edit=edit) for k in DETAILS for s in [k[0]]}
    crawler, courses, secs = _run_crawl(tmp_path, monkeypatch, _cascade_handler(calls, cascade, DETAILS),
                                        {"CS", "STAT", "RHET"})
    assert len(courses) == 3 and "reading course by course" in capsys.readouterr().err
    real = {x.crn: x for f in DETAILS.values() for x in parse_course_xml((XML / f).read_bytes())[1]}
    assert all(x == real[x.crn] for x in secs)


def test_a_subject_not_read_comes_whole_from_the_mirror(tmp_path):
    import pipeline.course_explorer as ce

    class Unread(ce.ApiCrawler):
        async def crawl_term(self, term, subjects):
            self.failed, self.unread = [("STAT", "*")], [("STAT", "*")]
            return [], [], {}

    conn = db.connect(tmp_path / "t.db")
    n, used = ce.load_term(conn, "2027-sp", {"STAT"}, "api", CSV / "2027-sp.csv", crawler=Unread(cache_dir=tmp_path))
    assert used == "cis-api-partial" and n > 0
    assert conn.execute("SELECT COUNT(*) FROM courses WHERE subject='STAT'").fetchone()[0] > 0


@pytest.mark.skipif(not (XML / "2027-sp_STAT_cascade.xml").exists(), reason="no real mode=cascade answer saved yet")
def test_real_cascade_answer_gives_stat107_as_mode_detail_does():
    from pipeline.course_explorer import _differs, parse_subject_cascade

    got = {c.number: (c, s) for c, s in parse_subject_cascade((XML / "2027-sp_STAT_cascade.xml").read_bytes())}
    assert _differs(got["107"], parse_course_xml((XML / "2027-sp_STAT107_detail.xml").read_bytes())) == ""


def test_when_reading_by_subject_doesnt_work_it_stops_early(tmp_path, monkeypatch, capsys):
    import pipeline.course_explorer as ce

    calls = []
    term = ce.parse_index_xml((XML / "schedule_2027_spring.xml").read_bytes(), "subject")
    subjects = {s for s, _ in term[:30]} | {"CS"}
    cascade = {s: 202 for s in subjects}  # every subject "not ready"
    crawler, courses, secs = _run_crawl(tmp_path, monkeypatch, _cascade_handler(calls, cascade, DETAILS), subjects)
    assert [c.number for c in courses] == ["124"] and "reading course by course" in capsys.readouterr().err
    assert len([c for c in calls if c[1] == "cascade"]) <= ce.CASCADE_PROBE * 8  # only the probe's subjects, retried

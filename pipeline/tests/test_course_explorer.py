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

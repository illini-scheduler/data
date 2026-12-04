"""Final exams from the API's finalexam.xml (#11), and the 3am to 7am Central read window and backoff (#10)."""

import asyncio
import json
import re
import time
from datetime import UTC, datetime

import httpx
import pytest
from lxml import html as lhtml

import pipeline.course_explorer as ce
from pipeline import db
from pipeline.config import FIXTURES
from pipeline.timeparse import parse_time

XML = FIXTURES / "course-explorer"
WEB = FIXTURES / "course-explorer-web"


def reference_rows(page: bytes) -> list[dict]:
    """The rows the pipeline read from Course Explorer's web fragment (`/ajax/finalexam/...`) before #9: the
    parse_final_exams it used, kept here as the reference the XML must match."""
    out = []
    for row in lhtml.fromstring(page).xpath("//table[@id='finalexam-course-table']//tbody/tr"):
        tds = row.findall("td")
        cell = [" ".join(td.text_content().split()) for td in tds]
        m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", cell[2])
        rooms = [t.strip() for t in tds[6].itertext() if t.strip()]
        date = f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
        out.append({"crn": cell[1], "code": cell[0], "date": date, "start": parse_time(cell[4]),
                    "end": parse_time(cell[5]), "room": "; ".join(rooms), "type": cell[7]})
    return out


def key(r: dict) -> tuple:
    return tuple(sorted(r.items()))


def test_finalexam_xml_gives_the_rows_the_web_fragment_did():
    xml = ce.parse_final_exams_xml((XML / "2026-fa_MATH221_finalexam.xml").read_bytes())
    web = reference_rows((WEB / "finalexam_2026-fa_MATH221.html").read_bytes())
    assert len(xml) == 8 and sorted(map(key, xml)) == sorted(map(key, web))
    assert {"crn": "47023", "code": "AL2", "date": "2026-12-14", "start": 810, "end": 990,
            "room": "1320 Digital Computer Laboratory; 1090 Lincoln Hall; 151 Loomis Laboratory",
            "type": "Combined"} in xml
    assert {r["type"] for r in xml} == {"Combined", "Conflict"}


def test_a_course_without_a_final_has_no_rows():
    assert ce.parse_final_exams_xml((XML / "2026-fa_CS124_finalexam.xml").read_bytes()) == []
    assert reference_rows((WEB / "finalexam_2026-fa_CS124.html").read_bytes()) == []


@pytest.mark.parametrize("utc,left", [
    ("2026-12-04T09:00:00+00:00", 4 * 3600),  # 3am CST
    ("2026-12-04T12:59:00+00:00", 60),  # 6:59am CST
    ("2026-12-04T13:00:00+00:00", 0),  # 7am CST
    ("2026-12-04T08:59:00+00:00", 0),  # 2:59am CST
    ("2026-07-01T09:00:00+00:00", 3 * 3600),  # 4am CDT: the nightly's 09:00 UTC in summer
    ("2026-12-04T21:00:00+00:00", 0),
])
def test_read_window_is_3am_to_7am_central(utc, left):
    assert ce.window_seconds_left(datetime.fromisoformat(utc)) == left


def _no_sleep(monkeypatch):
    orig = ce.asyncio.sleep
    monkeypatch.setattr(ce.asyncio, "sleep", lambda *_: orig(0))


def test_no_request_after_the_window_ends(tmp_path):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    async def go():
        crawler = ce.ApiCrawler(cache_dir=tmp_path, deadline=time.monotonic() - 1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            await crawler.get(c, "schedule/2027/spring/CS/124.xml?mode=detail")

    with pytest.raises(ce.PastWindow):
        asyncio.run(go())
    assert calls == []


def test_429_pauses_every_request_for_retry_after(tmp_path, monkeypatch):
    waits: list[float] = []
    orig = ce.asyncio.sleep

    async def fake_sleep(s):
        waits.append(s)
        await orig(0)

    monkeypatch.setattr(ce.asyncio, "sleep", fake_sleep)
    answers = iter([httpx.Response(429, headers={"Retry-After": "20"}), httpx.Response(200, content=b"<x/>")])

    async def go():
        crawler = ce.ApiCrawler(cache_dir=tmp_path)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: next(answers))) as c:
            return await crawler.get(c, "schedule/2027/spring/CS/124.xml?mode=detail"), crawler

    body, crawler = asyncio.run(go())
    assert body == b"<x/>" and crawler.requests == 2
    assert crawler._pause_until > time.monotonic() + 15  # the next request, from any worker, waits out Retry-After


def test_requests_are_paced(tmp_path, monkeypatch):
    waits: list[float] = []
    orig = ce.asyncio.sleep

    async def fake_sleep(s):
        waits.append(s)
        await orig(0)

    monkeypatch.setattr(ce.asyncio, "sleep", fake_sleep)

    async def go():
        crawler = ce.ApiCrawler(cache_dir=tmp_path, interval=0.25)
        ok = httpx.MockTransport(lambda r: httpx.Response(200, content=b"<x/>"))
        async with httpx.AsyncClient(transport=ok) as c:
            await asyncio.gather(*(crawler.get(c, f"schedule/2027/spring/CS/{n}.xml?mode=detail") for n in range(4)))

    asyncio.run(go())
    assert len(waits) == 3 and max(waits) > 0.7  # 4 requests start 0.25 s apart: at most 4 a second


def test_auto_reads_the_mirror_outside_the_window(tmp_path, monkeypatch):
    monkeypatch.setattr(ce, "window_seconds_left", lambda now=None: 0.0)
    monkeypatch.setattr(ce, "api_reachable", lambda: pytest.fail("Course Explorer was asked outside the window"))
    conn = db.connect(tmp_path / "t.db")
    n, used = ce.load_term(conn, "2027-sp", {"CS"}, "auto", FIXTURES / "course-catalog" / "2027-sp.csv")
    assert used == "wade-course-catalog" and n > 0


def _conn_with_courses(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    c, s = ce.parse_catalog_csv(FIXTURES / "course-catalog" / "2026-fa.csv")
    ce.store(conn, "2026-fa", c, s, "wade-course-catalog", "")
    return conn


def _finals_server(asked: list[str], public: bool = True):
    def handler(request):
        asked.append(request.url.path)
        m = re.search(r"/(\w+)/(\d+)/finalexam\.xml$", request.url.path)
        f = XML / f"2026-fa_{m.group(1)}{m.group(2)}_finalexam.xml"
        return httpx.Response(200, content=f.read_bytes()) if public and f.exists() else httpx.Response(404)
    return handler


def test_load_finals_reads_due_courses_and_writes_the_table(tmp_path, monkeypatch):
    _no_sleep(monkeypatch)
    conn = _conn_with_courses(tmp_path)
    asked: list[str] = []
    real = httpx.AsyncClient
    server = httpx.MockTransport(_finals_server(asked))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=server, **kw))
    now = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)
    msg = ce.load_finals(conn, "2026-fa", None, ce.ApiCrawler(cache_dir=tmp_path, refresh=True), now, tmp_path)
    n_courses = len({p.rsplit("/", 2)[0] for p in asked})
    q = "SELECT COUNT(DISTINCT subject || number) FROM sections WHERE term='2026-fa'"
    assert n_courses == conn.execute(q).fetchone()[0]
    rows = conn.execute("SELECT crn, date, type FROM final_exams WHERE term='2026-fa' AND crn='47023'").fetchall()
    assert sorted(map(tuple, rows)) == [("47023", "2026-12-14", "Combined"), ("47023", "2026-12-15", "Conflict")]
    assert "read now" in msg
    # read again the next night: nothing is due for a week, and the rows still come from the saved state
    asked.clear()
    ce.load_finals(conn, "2026-fa", None, ce.ApiCrawler(cache_dir=tmp_path, refresh=True),
                   datetime(2026, 12, 6, 9, 30, tzinfo=UTC), tmp_path)
    assert asked == [] and conn.execute("SELECT COUNT(*) FROM final_exams").fetchone()[0] == 8 + len(
        ce.parse_final_exams_xml((XML / "2026-fa_STAT107_finalexam.xml").read_bytes())) + len(
        ce.parse_final_exams_xml((XML / "2026-fa_RHET105_finalexam.xml").read_bytes()))
    saved = json.loads((tmp_path / "2026-fa.json").read_text())
    assert saved["CS 124"] == {"checked": "2026-12-05T09:30:00+00:00", "rows": []}


def test_load_finals_stops_when_the_terms_finals_arent_public(tmp_path, monkeypatch):
    _no_sleep(monkeypatch)
    conn = _conn_with_courses(tmp_path)
    asked: list[str] = []
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(_finals_server(asked, public=False)), **kw))
    now = datetime(2026, 12, 5, 9, tzinfo=UTC)
    ce.load_finals(conn, "2026-fa", None, ce.ApiCrawler(cache_dir=tmp_path), now, tmp_path)
    assert len(asked) == 3  # the probe only
    assert json.loads((tmp_path / "2026-fa.json").read_text()) == {}  # nothing recorded: tried again tomorrow


def test_load_finals_outside_the_window_reads_nothing(tmp_path, monkeypatch):
    conn = _conn_with_courses(tmp_path)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: pytest.fail("Course Explorer was asked outside the window"))
    msg = ce.load_finals(conn, "2026-fa", None, now=datetime(2026, 12, 4, 21, tzinfo=UTC), state_dir=tmp_path)
    assert msg.startswith("2026-fa: final exams for 0 courses")

"""pipeline/registrar.py: term dates read from the Registrar's academic calendars (site DECISIONS D131, #28)."""

import httpx

from pipeline import registrar
from pipeline.config import FIXTURES

PAGES = FIXTURES / "registrar"
# What the site's web/lib/terms.ts copied by hand from the same two pages on 2026-11-17
FALL_2026 = {"start": "2026-08-24", "end": "2026-12-09", "a_end": "2026-10-16", "b_start": "2026-10-19",
             "breaks": [["2026-09-07", "2026-09-07", "Labor Day"], ["2026-11-21", "2026-11-29", "Fall Break"]]}
SPRING_2027 = {"start": "2027-01-19", "end": "2027-05-05", "a_end": "2027-03-12", "b_start": "2027-03-22",
               "breaks": [["2027-03-13", "2027-03-21", "Spring Break"]]}
# Checked by hand against the saved pages (#31). Summer: each "First/Last day of instruction for POT ..." row; the
# page's list of parts gives 8/7 as the last day of S2, B and S2B because it includes finals, the table's 8/5 doesn't
SUMMER_2027 = {
    "start": "2027-05-17", "end": "2027-08-05",
    "parts": {"SF": ["2027-05-17", "2027-08-05"], "1": ["2027-05-17", "2027-08-05"],
              "S1": ["2027-05-17", "2027-06-11"], "A": ["2027-05-17", "2027-06-25"],
              "S18": ["2027-05-17", "2027-07-09"], "S2": ["2027-06-14", "2027-08-05"],
              "S2A": ["2027-06-14", "2027-07-09"], "B": ["2027-06-28", "2027-08-05"],
              "S2B": ["2027-07-12", "2027-08-05"]},
    "breaks": [["2027-05-31", "2027-05-31", "Memorial Day"], ["2027-06-18", "2027-06-18", "Juneteenth"],
               ["2027-07-05", "2027-07-05", "Independence Day"]]}
# "4 week session (12/18/2026 - 1/15/2027)"; its December dates are in 2026
WINTER_2027 = {"start": "2026-12-18", "end": "2027-01-15", "parts": {},
               "breaks": [["2026-12-25", "2026-12-25", "Holiday"], ["2027-01-01", "2027-01-01", "Holiday"]]}


def page(term):
    return (PAGES / f"{term}.html").read_text(encoding="utf-8")


def test_the_index_links_each_term_by_name():
    pages = registrar.term_pages((PAGES / "index.html").read_text(encoding="utf-8"))
    assert pages["2026-fa"] == "https://registrar.illinois.edu/fall-2026-academic-calendar/"
    assert pages["2027-sp"].endswith("/spring-academic-calendar-27/")
    assert {"2027-wi", "2027-su"} <= set(pages)


def test_reads_the_same_dates_as_the_hand_copy():
    got = registrar.parse(page("2026-fa"), "2026-fa", "u", "2026-12-06")
    assert got is not None
    assert {k: got[k] for k in FALL_2026} == FALL_2026 and got["source"] == "u" and got["read_on"] == "2026-12-06"
    got = registrar.parse(page("2027-sp"), "2027-sp")
    assert got is not None
    # spring's "B =" line says 3/15, the Monday before Spring Break; "Classes begin 3/22/2027 after spring break"
    assert {k: got[k] for k in SPRING_2027} == SPRING_2027


def test_reads_summer_and_winter_with_their_parts_of_term():
    for term, want in (("2027-su", SUMMER_2027), ("2027-wi", WINTER_2027)):
        got = registrar.parse(page(term), term, "u", "2026-12-12")
        assert got is not None and {k: got[k] for k in want} == want and "a_end" not in got
    no_last = page("2027-su").replace("Last day of instruction for POTs SF, 1,", "Classes end for POTs SF, 1,")
    assert registrar.parse(no_last, "2027-su") is None
    assert registrar.parse(page("2027-wi").replace("First day of instruction", "Begin"), "2027-wi") is None


def test_a_page_missing_a_date_is_left_out():
    assert registrar.parse(page("2026-fa").replace("Last day of instruction", "Last day"), "2026-fa") is None
    assert registrar.parse("<p>nothing</p>", "2026-fa") is None


def test_date_rows_and_ranges():
    rows = registrar.rows(["March 13-21", "Spring Break", "November 30 - December 2", "Two", "lines", "x"], 2027)
    assert rows == [("2027-03-13", "2027-03-21", "Spring Break"), ("2027-11-30", "2027-12-02", "Two lines x")]


def test_run_reads_each_term_and_skips_what_it_cant_read():
    index = (PAGES / "index.html").read_text(encoding="utf-8")
    urls = registrar.term_pages(index)

    def handler(req):
        url = str(req.url)
        if url == registrar.INDEX:
            return httpx.Response(200, text=index)
        if url == urls["2026-fa"]:
            return httpx.Response(200, text=page("2026-fa"))
        return httpx.Response(500)

    got = registrar.run(httpx.Client(transport=httpx.MockTransport(handler)), ["2026-fa", "2027-sp", "2027-su"],
                        today="2026-12-06")
    assert list(got) == ["2026-fa"]  # Spring and Summer 2027's pages failed
    down = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    assert registrar.run(down, ["2026-fa"]) == {}


def test_offline_drill_reads_the_saved_pages():
    got = registrar.from_fixtures(["2026-fa", "2027-sp", "2027-wi", "2027-su", "2027-fa"])
    assert set(got) == {"2026-fa", "2027-sp", "2027-wi", "2027-su"}

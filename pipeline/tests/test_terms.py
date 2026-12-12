"""pipeline/terms.py: the nightly works out the terms itself (site DECISIONS D131, #108)."""

import json
from datetime import date, timedelta

import httpx

from pipeline import fetch, terms
from pipeline.config import CIS_BASE, WADE_RAW
from pipeline.tests.test_term_watch import index, term_page, year


def trio(t):
    return (t.current, t.next, t.winter)


NOW = terms.Terms("2026-fa", "2027-sp", "2027-wi", "2026-su", tuple(fetch.DEFAULT_HISTORY_TERMS))


def test_history_reproduces_the_hand_kept_list_and_moves_with_the_next_term():
    assert terms.history("2027-sp", "2027-wi") == tuple(fetch.DEFAULT_HISTORY_TERMS)
    after = terms.history("2027-fa", "2027-wi")
    assert after[0] == "2023-sp" and after[-3:] == ("2027-sp", "2027-su", "2027-fa")
    assert sum(t.endswith(("-fa", "-sp")) for t in after) == 10
    assert "2023-wi" not in after and "2024-wi" in after


def test_resolve_rolls_over_when_a_newer_fall_or_spring_is_published():
    assert terms.resolve([], NOW) == NOW
    got = terms.resolve(["2027-su"], NOW)  # a summer alone isn't a rollover, but it's the coming summer (#30)
    assert trio(got) == trio(NOW) and got.summer == "2027-su" and got.history[-1] == "2027-su"
    got = terms.resolve(["2027-su", "2027-fa"], NOW)
    assert (got.current, got.next, got.winter, got.summer) == ("2027-sp", "2027-fa", "2027-wi", "2027-su")
    assert trio(terms.resolve(["2028-wi", "2028-sp", "2027-fa"], NOW)) == ("2027-fa", "2028-sp", "2028-wi")


def test_the_floor_is_what_the_site_serves_when_its_later_so_a_rollover_is_never_undone():
    served = {"current_term": "2027-sp", "next_term": "2027-fa",
              "history_terms": ["2027-wi", "2027-sp", "2027-su", "2027-fa"]}
    assert trio(terms.floor(served, NOW)) == ("2027-sp", "2027-fa", "2027-wi")
    assert terms.floor(served, NOW).summer == "2027-su"
    assert terms.floor({"current_term": "2026-sp", "next_term": "2026-fa"}, NOW) == NOW  # older: the defaults
    assert terms.floor(None, NOW) == NOW
    assert terms.floor({"next_term": 3}, NOW) == NOW


def _client(pages, mirrored=()):
    def handler(req):
        url = str(req.url)
        if req.method == "HEAD":
            return httpx.Response(200 if any(url.endswith(f"/{t}.csv") for t in mirrored) else 404)
        if url in pages:
            return httpx.Response(200, content=pages[url])
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _march_2027(fall_published=True):
    pages = {
        f"{CIS_BASE}/schedule.xml": index([2026, 2027]),
        f"{CIS_BASE}/schedule/2026.xml": year(2026, ["Spring", "Summer", "Fall"]),
        f"{CIS_BASE}/schedule/2027.xml": year(2027, ["Winter", "Spring", "Summer", "Fall"]),
        f"{CIS_BASE}/schedule/2027/winter.xml": term_page(["CS"]),
        f"{CIS_BASE}/schedule/2027/spring.xml": term_page(["CS"]),
        f"{CIS_BASE}/schedule/2027/summer.xml": term_page(["CS"]),
    }
    if fall_published:
        pages[f"{CIS_BASE}/schedule/2027/fall.xml"] = term_page(["CS", "MATH"])
    return pages


def test_tonight_rolls_over_once_fall_is_published(monkeypatch):
    monkeypatch.setattr(terms, "defaults", lambda: NOW)
    monkeypatch.setattr(terms, "served_meta", lambda c: None)
    got, notes = terms.tonight(_client(_march_2027(), mirrored=["2027-fa"]), wait=0)
    assert (got.current, got.next, got.summer) == ("2027-sp", "2027-fa", "2027-su")
    assert notes == ["rollover: 2026-fa and 2027-sp -> 2027-sp and 2027-fa"]
    got, notes = terms.tonight(_client(_march_2027(fall_published=False)), wait=0)
    assert trio(got) == trio(NOW) and got.summer == "2027-su" and notes == []  # the summer alone moves


def test_a_new_term_the_mirror_lacks_waits_for_the_read_window(monkeypatch):
    from pipeline import course_explorer

    monkeypatch.setattr(terms, "defaults", lambda: NOW)
    monkeypatch.setattr(terms, "served_meta", lambda c: None)
    monkeypatch.setattr(course_explorer, "window_seconds_left", lambda: 0)
    got, notes = terms.tonight(_client(_march_2027()), wait=0)
    assert (got.current, got.next) == ("2026-fa", "2027-sp") and "outside Course Explorer's read window" in notes[0]
    monkeypatch.setattr(course_explorer, "window_seconds_left", lambda: 3600)
    assert terms.tonight(_client(_march_2027()), wait=0)[0].next == "2027-fa"


def test_course_explorer_down_keeps_the_floor(monkeypatch):
    monkeypatch.setattr(terms, "defaults", lambda: NOW)
    monkeypatch.setattr(terms, "served_meta", lambda c: None)
    got, notes = terms.tonight(_client({}), wait=0)
    assert got == NOW and "couldn't be read" in notes[0]


def test_write_then_read(tmp_path, monkeypatch):
    monkeypatch.setattr(terms, "tonight", lambda client: (NOW, []))
    out = tmp_path / "terms.json"
    assert terms.main(["--write", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["next"] == "2027-sp"
    assert terms.read(out) == NOW
    assert terms.read(None) is None and terms.read(tmp_path / "missing.json") is None
    (tmp_path / "bad.json").write_text("{}", encoding="utf-8")
    assert terms.read(tmp_path / "bad.json") is None
    assert WADE_RAW.startswith("https://")


# How each term ends, as the Registrar's calendars have it (fall about December 10, spring May 5, summer August 5,
# winter January 15); the export reads them from meta.json `term_dates`
def _ends(term):
    return {"fa": "12-10", "sp": "05-05", "su": "08-05", "wi": "01-15"}[term[-2:]]


DATES = {f"{y}-{s}": {"end": f"{y}-{_ends(s)}"} for y in range(2026, 2030) for s in ("wi", "sp", "su", "fa")}
DATES["2026-fa"]["end"] = "2026-12-09"  # the Fall 2026 calendar (fixtures/registrar/2026-fa.html)


def test_open_terms_are_the_ones_students_can_still_plan():
    """#31: on 2026-12-12 Fall 2026 has ended and the coming winter is open; once Summer and Fall 2027 are published
    and Spring 2027 has ended, it's the summer and the fall."""
    assert terms.open_terms(NOW, DATES, "2026-12-12") == (["2027-wi", "2027-sp"], [])
    may = terms.Terms("2027-sp", "2027-fa", "2027-wi", "2027-su", ())
    assert terms.open_terms(may, DATES, "2027-05-10")[0] == ["2027-su", "2027-fa"]
    # a calendar that couldn't be read keeps the term open, with a note; a term whose sections weren't read is left out
    got, notes = terms.open_terms(NOW, {}, "2026-12-12")
    assert got == ["2026-fa", "2027-wi", "2027-sp"] and notes[0] == "2026-fa: no calendar dates; kept open"
    assert terms.open_terms(NOW, DATES, "2026-12-12", loaded={"2026-fa", "2027-sp"})[0] == ["2027-sp"]
    # the next term is always open, even when its sections weren't read
    assert terms.open_terms(NOW, DATES, "2026-12-12", loaded=set())[0] == ["2027-sp"]


# When Course Explorer published each term. Winter 2027 was in the nightly build of 2026-11-27 (the "Winter session"
# commit); Summer 2027 was still unpublished on 2026-12-12 (its page was 404). The others are ASSUMED from the usual
# pattern: summer and fall in early March, spring in mid-October, winter late in October.
PUBLISHED = {
    "2026-su": "2026-01-01", "2026-fa": "2026-01-01", "2027-sp": "2026-01-01",  # already out when the walk starts
    "2027-wi": "2026-11-27",
    "2027-su": "2027-03-08", "2027-fa": "2027-03-08",  # assumed
    "2028-sp": "2027-10-11", "2028-wi": "2027-10-25",  # assumed
    "2028-su": "2028-03-06", "2028-fa": "2028-03-06",  # assumed
    "2029-sp": "2028-10-09", "2029-wi": "2028-10-23",  # assumed
}
# the 15th of each month: current, next, winter, summer, open terms
YEAR = [
    ("2026-12", "2026-fa", "2027-sp", "2027-wi", "2026-su", ["2027-wi", "2027-sp"]),
    ("2027-01", "2026-fa", "2027-sp", "2027-wi", "2026-su", ["2027-wi", "2027-sp"]),
    ("2027-02", "2026-fa", "2027-sp", "2027-wi", "2026-su", ["2027-sp"]),
    ("2027-03", "2027-sp", "2027-fa", "2027-wi", "2027-su", ["2027-sp", "2027-su", "2027-fa"]),
    ("2027-04", "2027-sp", "2027-fa", "2027-wi", "2027-su", ["2027-sp", "2027-su", "2027-fa"]),
    ("2027-05", "2027-sp", "2027-fa", "2027-wi", "2027-su", ["2027-su", "2027-fa"]),
    ("2027-06", "2027-sp", "2027-fa", "2027-wi", "2027-su", ["2027-su", "2027-fa"]),
    ("2027-07", "2027-sp", "2027-fa", "2027-wi", "2027-su", ["2027-su", "2027-fa"]),
    ("2027-08", "2027-sp", "2027-fa", "2027-wi", "2027-su", ["2027-fa"]),
    ("2027-09", "2027-sp", "2027-fa", "2027-wi", "2027-su", ["2027-fa"]),
    ("2027-10", "2027-fa", "2028-sp", "2027-wi", "2027-su", ["2027-fa", "2028-sp"]),
    ("2027-11", "2027-fa", "2028-sp", "2028-wi", "2027-su", ["2027-fa", "2028-wi", "2028-sp"]),
    ("2027-12", "2027-fa", "2028-sp", "2028-wi", "2027-su", ["2028-wi", "2028-sp"]),
    ("2028-01", "2027-fa", "2028-sp", "2028-wi", "2027-su", ["2028-wi", "2028-sp"]),
    ("2028-02", "2027-fa", "2028-sp", "2028-wi", "2027-su", ["2028-sp"]),
    ("2028-03", "2028-sp", "2028-fa", "2028-wi", "2028-su", ["2028-sp", "2028-su", "2028-fa"]),
    ("2028-04", "2028-sp", "2028-fa", "2028-wi", "2028-su", ["2028-sp", "2028-su", "2028-fa"]),
    ("2028-05", "2028-sp", "2028-fa", "2028-wi", "2028-su", ["2028-su", "2028-fa"]),
    ("2028-06", "2028-sp", "2028-fa", "2028-wi", "2028-su", ["2028-su", "2028-fa"]),
    ("2028-07", "2028-sp", "2028-fa", "2028-wi", "2028-su", ["2028-su", "2028-fa"]),
    ("2028-08", "2028-sp", "2028-fa", "2028-wi", "2028-su", ["2028-fa"]),
    ("2028-09", "2028-sp", "2028-fa", "2028-wi", "2028-su", ["2028-fa"]),
    ("2028-10", "2028-fa", "2029-sp", "2028-wi", "2028-su", ["2028-fa", "2029-sp"]),
    ("2028-11", "2028-fa", "2029-sp", "2029-wi", "2028-su", ["2028-fa", "2029-wi", "2029-sp"]),
]


def test_two_years_of_nights():
    """#33: every night from December 2026 to November 2028, the terms tonight's build works out from what Course
    Explorer has published, starting from the night before. Fails if resolve() stops moving to a published term."""
    t = NOW
    day, last = date(2026, 12, 1), date(2028, 11, 30)
    seen = {}
    while day <= last:
        night = day.isoformat()
        t = terms.resolve([term for term, on in PUBLISHED.items() if on <= night], t)
        if day.day == 15:
            seen[night[:7]] = (t.current, t.next, t.winter, t.summer, terms.open_terms(t, DATES, night)[0])
        day += timedelta(days=1)
    assert seen == {month: tuple(rest) for month, *rest in YEAR}

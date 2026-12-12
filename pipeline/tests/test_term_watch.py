import httpx
import pytest

from pipeline import term_watch
from pipeline.config import CIS_BASE

NS = 'xmlns:ns2="http://rest.cis.illinois.edu"'
RealClient = httpx.Client  # main() is tested with httpx.Client patched to this fake


class FakeClient(RealClient):
    calls: list[str]


def index(years):
    items = "".join(f'<calendarYear id="{y}" href="{CIS_BASE}/schedule/{y}.xml">{y}</calendarYear>' for y in years)
    return f'<ns2:schedule {NS}><calendarYears>{items}</calendarYears></ns2:schedule>'.encode()


def year(y, seasons):
    items = "".join(f'<term id="1{y}x">{s} {y}</term>' for s in seasons)
    return f'<ns2:calendarYear {NS} year="{y}"><terms>{items}</terms></ns2:calendarYear>'.encode()


def client(pages, codes=None) -> FakeClient:
    calls: list[str] = []

    def handler(req):
        calls.append(str(req.url))
        url = str(req.url)
        code = (codes or {}).get(url, 200 if url in pages else 404)
        return httpx.Response(code, content=pages.get(url, b"") if code == 200 else b"")

    c = FakeClient(transport=httpx.MockTransport(handler))
    c.calls = calls
    return c


def term_page(subjects):
    items = "".join(f'<subject id="{s}">{s}</subject>' for s in subjects)
    return f'<ns2:term {NS}><subjects>{items}</subjects></ns2:term>'.encode()


def pages_for(spring_only_2027=True, fall_published=True):
    """Course Explorer as in November 2026: Summer and Fall 2027 in the index, their pages 404 until published."""
    pages = {
        f"{CIS_BASE}/schedule.xml": index([2004, 2005, 2025, 2026, 2027]),
        f"{CIS_BASE}/schedule/2026.xml": year(2026, ["Spring", "Summer", "Fall"]),
        f"{CIS_BASE}/schedule/2027.xml": year(2027, ["Spring"] if spring_only_2027 else ["Spring", "Summer", "Fall"]),
    }
    if fall_published:
        pages[f"{CIS_BASE}/schedule/2027/fall.xml"] = term_page(["CS", "MATH"])
    return pages


def test_reads_only_the_two_newest_years():
    c = client(pages_for())
    assert term_watch.listed_terms(c, wait=0) == ["2026-sp", "2026-su", "2026-fa", "2027-sp"]
    assert len(c.calls) == 3  # the index and two years, never the 2004 one


def test_nothing_newer_while_the_next_term_is_the_newest():
    assert term_watch.newer_than(term_watch.listed_terms(client(pages_for()), wait=0), "2027-sp") == []


def test_listed_but_unpublished_terms_dont_count():
    """November 2026: the index already lists Summer and Fall 2027, but their pages are 404."""
    new, listed = term_watch.new_terms(client(pages_for(False, fall_published=False)), "2027-sp", wait=0)
    assert listed == ["2027-su", "2027-fa"] and new == []


def test_fall_published_but_not_rolled_over_says_where_to_look():
    new, _ = term_watch.new_terms(client(pages_for(False)), "2027-sp", wait=0)
    assert new == ["2027-fa"]  # summer still unpublished
    assert term_watch.issue_title(new) == "The site hasn't moved to Fall 2027"
    body = term_watch.issue_body(new, "2026-fa", "2027-sp")
    assert "rolls over by itself" in body and "Work out tonight's terms" in body and "#33" in body
    assert "CURRENT_TERM" not in body and "tools.release" not in body  # nothing to change by hand (D131)


def test_retries_a_202_then_gives_up():
    pages = pages_for()
    c = client(pages, {f"{CIS_BASE}/schedule.xml": 202})
    with pytest.raises(RuntimeError, match="HTTP 202 after 3 tries"):
        term_watch.listed_terms(c, wait=0)
    assert len(c.calls) == 3


def test_main_exit_codes(tmp_path, monkeypatch):
    from pipeline import terms

    monkeypatch.setattr(terms, "served_meta", lambda c: {"current_term": "2026-fa", "next_term": "2027-sp"})
    for published, code in ((False, 0), (True, term_watch.CHANGED)):
        pages = pages_for(False, fall_published=published)
        monkeypatch.setattr(term_watch.httpx, "Client", lambda *a, pages=pages, **k: client(pages))
        issue, title = tmp_path / f"i{code}.md", tmp_path / f"t{code}.txt"
        assert term_watch.main(["--issue", str(issue), "--title", str(title)]) == code
        assert issue.exists() == (code == term_watch.CHANGED)
        if code:
            assert title.read_text(encoding="utf-8") == "The site hasn't moved to Fall 2027"
    # once the site serves Fall 2027, the same Course Explorer is nothing to report
    monkeypatch.setattr(terms, "served_meta", lambda c: {"current_term": "2027-sp", "next_term": "2027-fa"})
    assert term_watch.main([]) == 0


SERVED = {"current_term": "2026-fa", "next_term": "2027-sp", "open_terms": ["2027-wi", "2027-sp"],
          "term_dates": {"2027-wi": {"end": "2027-01-15"}, "2027-sp": {"end": "2027-05-05"}}}


def test_summer_and_winter_problems():
    """#33: a published summer or winter that hasn't ended and isn't open, and an open term without dates."""
    assert term_watch.session_problems(SERVED, ["2026-su", "2027-wi"], "2026-12-12") == {}
    got = term_watch.session_problems(SERVED, ["2026-su", "2027-wi", "2027-su"], "2026-12-12")
    assert list(got) == ["open:2027-su"] and "Summer 2027" in got["open:2027-su"]
    ended = {**SERVED, "current_term": "2027-sp", "open_terms": ["2027-sp"]}
    assert term_watch.session_problems(ended, ["2027-wi"], "2027-02-01") == {}  # Winter 2027 is over
    no_dates = {**SERVED, "term_dates": {"2027-sp": {"end": "2027-05-05"}}}
    assert list(term_watch.session_problems(no_dates, ["2027-wi"], "2026-12-12")) == ["dates:2027-wi"]


def test_an_issue_waits_3_or_7_nights_and_a_fixed_problem_is_forgotten():
    problems = {"open:2027-su": "not open", "dates:2027-wi": "no dates"}
    seen, late = term_watch.overdue(problems, {}, "2027-03-10")
    assert seen == {"open:2027-su": "2027-03-10", "dates:2027-wi": "2027-03-10"} and late == []
    assert term_watch.overdue(problems, seen, "2027-03-12")[1] == []
    assert term_watch.overdue(problems, seen, "2027-03-13")[1] == ["not open"]
    assert term_watch.overdue(problems, seen, "2027-03-17")[1] == ["no dates", "not open"]
    assert term_watch.overdue({}, seen, "2027-03-17") == ({}, [])


def test_main_counts_nights_in_the_state_file(tmp_path, monkeypatch):
    from pipeline import terms

    pages = pages_for(False, fall_published=False)
    pages[f"{CIS_BASE}/schedule/2027/summer.xml"] = term_page(["CS"])
    monkeypatch.setattr(terms, "served_meta", lambda c: SERVED)
    monkeypatch.setattr(term_watch.httpx, "Client", lambda *a, **k: client(pages))
    state, issue, title = tmp_path / "s.json", tmp_path / "i.md", tmp_path / "t.txt"
    args = ["--state", str(state), "--issue", str(issue), "--title", str(title)]
    assert term_watch.main([*args, "--today", "2027-03-10"]) == 0 and not issue.exists()
    assert term_watch.main([*args, "--today", "2027-03-13"]) == term_watch.CHANGED
    assert "Summer 2027 is published" in issue.read_text(encoding="utf-8")
    assert title.read_text(encoding="utf-8") == "The site's summer or winter terms are behind"
    state.write_text("not json", encoding="utf-8")  # a broken file starts the count again
    assert term_watch.main([*args, "--today", "2027-03-14"]) == 0

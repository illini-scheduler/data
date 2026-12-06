"""pipeline/terms.py: the nightly works out the terms itself (site DECISIONS D131, #108)."""

import json

import httpx

from pipeline import fetch, terms
from pipeline.config import CIS_BASE, WADE_RAW
from pipeline.tests.test_term_watch import index, term_page, year


def trio(t):
    return (t.current, t.next, t.winter)


NOW = terms.Terms("2026-fa", "2027-sp", "2027-wi", tuple(fetch.DEFAULT_HISTORY_TERMS))


def test_history_reproduces_the_hand_kept_list_and_moves_with_the_next_term():
    assert terms.history("2027-sp", "2027-wi") == tuple(fetch.DEFAULT_HISTORY_TERMS)
    after = terms.history("2027-fa", "2027-wi")
    assert after[0] == "2023-sp" and after[-3:] == ("2027-sp", "2027-su", "2027-fa")
    assert sum(t.endswith(("-fa", "-sp")) for t in after) == 10
    assert "2023-wi" not in after and "2024-wi" in after


def test_resolve_rolls_over_when_a_newer_fall_or_spring_is_published():
    assert terms.resolve([], NOW) == NOW
    assert terms.resolve(["2027-su"], NOW) == NOW  # a summer alone isn't a rollover
    got = terms.resolve(["2027-su", "2027-fa"], NOW)
    assert (got.current, got.next, got.winter) == ("2027-sp", "2027-fa", "2027-wi")
    assert trio(terms.resolve(["2028-wi", "2028-sp", "2027-fa"], NOW)) == ("2027-fa", "2028-sp", "2028-wi")


def test_the_floor_is_what_the_site_serves_when_its_later_so_a_rollover_is_never_undone():
    served = {"current_term": "2027-sp", "next_term": "2027-fa", "history_terms": ["2027-wi", "2027-sp", "2027-fa"]}
    assert trio(terms.floor(served, NOW)) == ("2027-sp", "2027-fa", "2027-wi")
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
    assert (got.current, got.next) == ("2027-sp", "2027-fa")
    assert notes == ["rollover: 2026-fa and 2027-sp -> 2027-sp and 2027-fa"]
    got, notes = terms.tonight(_client(_march_2027(fall_published=False)), wait=0)
    assert got == NOW and notes == []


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

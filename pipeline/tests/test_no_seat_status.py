import json

from lxml import etree

from pipeline import course_explorer, db, export, gpa, instructors, offerings
from pipeline.config import FIXTURES


def test_export_has_no_seat_status(tmp_path):
    """Seat status isn't tracked (illini-scheduler#408, #9): the fields stay in the format but are empty, even when the
    mirror's CSV still carries an old status."""
    conn = db.connect(tmp_path / "t.db")
    for term in ("2026-fa", "2027-sp"):
        c, s = course_explorer.parse_catalog_csv(FIXTURES / "course-catalog" / f"{term}.csv")
        course_explorer.store(conn, term, c, s, "wade-course-catalog", "")
    conn.execute("UPDATE sections SET enrollment_status='Open' WHERE term='2027-sp'")
    df = gpa.load_gpa_csv(FIXTURES / "gpa" / "uiuc-gpa-dataset.csv")
    gpa.store(conn, gpa.compute(df))
    instructors.run(conn, df, False, tmp_path / "x.csv", tmp_path / "u.csv", tmp_path / "rmp")
    offerings.run(conn, "2027-sp")
    export.run(conn, tmp_path / "out")
    cs = json.loads((tmp_path / "out" / "course" / "CS" / "124.json").read_text())
    block = cs["terms"]["2027-sp"]
    assert block["status_known"] is False and block["n_open"] is None
    assert {(s["status"], s["status_at"], s["status_since"]) for s in block["sections"]} == {("", "", "")}
    assert cs["seat_events"] == []
    assert json.loads((tmp_path / "out" / "seat-events.json").read_text()) == []
    feed = etree.fromstring((tmp_path / "out" / "feeds" / "CS" / "124.xml").read_bytes())
    assert feed.xpath("//item") == []
    assert "no longer tracked" in feed.xpath("//channel/description/text()")[0]

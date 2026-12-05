from datetime import datetime

import pytest

from tools import nightly_gate


def at(utc: str) -> datetime:
    return datetime.fromisoformat(utc)


def meta(built_at: str, source: str = "cis-api") -> dict:
    return {"built_at": built_at, "next_term": "2027-sp", "terms": {"2027-sp": {"source": source}}}


@pytest.mark.parametrize("utc, go", [
    ("2026-12-05T08:23:00+00:00", False),  # 2:23am CST: before the window
    ("2026-12-05T09:23:00+00:00", True),   # 3:23am CST
    ("2026-12-05T11:23:00+00:00", True),   # 5:23am CST: 97 minutes left
    ("2026-12-05T11:45:00+00:00", False),  # 5:45am CST: 75 minutes left
    ("2026-12-05T17:49:00+00:00", False),  # 11:49am CST: the late start that published the mirror (#10)
    ("2026-07-01T08:23:00+00:00", True),   # 3:23am CDT
    ("2026-07-01T11:23:00+00:00", False),  # 6:23am CDT
])
def test_a_scheduled_run_reads_only_with_enough_of_the_window_left(utc, go):
    assert nightly_gate.decide("schedule", at(utc), None)[0] is go


def test_a_run_started_by_hand_always_reads():
    assert nightly_gate.decide("workflow_dispatch", at("2026-12-05T17:49:00+00:00"), None)[0] is True


def test_one_publish_from_the_api_a_day():
    now = at("2026-12-06T10:23:00+00:00")  # 4:23am CST, Dec 6
    assert nightly_gate.decide("schedule", now, meta("2026-12-06T09:23:10+00:00"))[0] is False
    # yesterday's build, or today's from the mirror, is read again
    assert nightly_gate.decide("schedule", now, meta("2026-12-05T17:50:03+00:00"))[0] is True
    assert nightly_gate.decide("schedule", now, meta("2026-12-06T09:23:10+00:00", "wade-course-catalog"))[0] is True

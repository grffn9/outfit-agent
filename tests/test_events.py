from datetime import UTC, date, datetime, timedelta

from outfit_agent import events, http
from tests.conftest import FIXTURES

ICS = (FIXTURES / "school.ics").read_text(encoding="utf-8")


def test_weekly_class_gym_and_no_deadlines_on_a_tuesday():
    found = events.parse_events(ICS, date(2026, 11, 24), date(2026, 11, 25))
    assert [e.title for e in found] == ["CS 2102 Lecture", "Gym"]
    lecture, gym = found
    assert lecture.start == datetime(2026, 11, 24, 15, 0, tzinfo=UTC)  # 10:00 Eastern
    assert lecture.location == "Science Hall 120"
    assert gym.end - gym.start == timedelta(hours=1)
    # "HW 5 due" (a zero-length Canvas-style deadline) is not something to dress for.


def test_excluded_class_and_all_day_events():
    found = events.parse_events(ICS, date(2026, 11, 26), date(2026, 11, 27))
    assert [(e.title, e.all_day) for e in found] == [("Thanksgiving Break", True)]
    assert found[0].when() == "all day"


def test_failed_feed_uses_last_good_copy(closet):
    url = "https://calendar.example.com/private-abc/basic.ics"
    events.load_events(
        [url], date(2026, 11, 24), date(2026, 11, 25), fetch=lambda u: ICS, cache=closet
    )
    warnings = []

    def offline(u):
        raise http.FetchError("could not reach calendar.example.com")

    found = events.load_events(
        [url],
        date(2026, 12, 1),
        date(2026, 12, 2),
        fetch=offline,
        cache=closet,
        warn=warnings.append,
    )
    assert [e.title for e in found] == ["CS 2102 Lecture"]
    assert "last copy" in warnings[0] and "private-abc" not in warnings[0]


def test_missing_feed_is_skipped_with_a_warning(tmp_path):
    warnings = []
    found = events.load_events(
        [str(tmp_path / "nope.ics")], date(2026, 11, 24), date(2026, 11, 25), warn=warnings.append
    )
    assert found == [] and "skipped" in warnings[0]


def test_active_hours_stretch_to_cover_events():
    early = events.Event("Practice", datetime(2026, 11, 24, 6, 0), datetime(2026, 11, 24, 7, 30))
    late = events.Event("Lab", datetime(2026, 11, 24, 21, 0), datetime(2026, 11, 24, 23, 0))
    assert events.active_hours([early, late], (8, 22)) == (5, 23)
    assert events.active_hours([], (8, 22)) == (8, 22)

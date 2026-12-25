from datetime import UTC, date, datetime, timedelta

import pytest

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


GOOD = "SUMMARY:Good\nDTSTART:20261124T100000\nDTEND:20261124T110000"
TUESDAY = (date(2026, 11, 24), date(2026, 11, 25))


def feed(*bodies: str) -> str:
    made = [f"BEGIN:VEVENT\nUID:{n}\n{body}\nEND:VEVENT\n" for n, body in enumerate(bodies)]
    return f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:test\n{''.join(made)}END:VCALENDAR\n"


def repeating(rule: str, first: str = "20261110") -> str:
    return f"SUMMARY:Odd\nDTSTART:{first}T090000\nDURATION:PT1H\nRRULE:{rule}"


@pytest.fixture
def expanded(monkeypatch):
    """Titles handed to the expander. Refuses "Odd" events, so a regression fails, not hangs."""
    titles = []
    real = events.recurring_ical_events.of

    def of(cal, **kwargs):
        titles.extend(str(e["SUMMARY"]) for e in cal.walk("VEVENT"))
        assert "Odd" not in titles, "a runaway event reached the expander"
        return real(cal, **kwargs)

    monkeypatch.setattr(events.recurring_ical_events, "of", of)
    return titles


@pytest.mark.parametrize(
    "event",
    [
        repeating("FREQ=DAILY;INTERVAL=0"),
        repeating("FREQ=DAILY;INTERVAL=-1"),
        repeating("FREQ=WEEKLY\nRRULE:FREQ=DAILY;INTERVAL=0"),
        repeating("FREQ=SECONDLY"),
        repeating("FREQ=MINUTELY", "20260101"),
        repeating("FREQ=HOURLY", "19000101"),
        repeating("FREQ=HOURLY;BYSETPOS=5"),
        repeating(f"FREQ=YEARLY;BYDAY=MO,TU;BYMINUTE={','.join(map(str, range(60)))}", "19000101"),
        repeating("FREQ=DAILY", "00010101"),
        repeating("FREQ=WEEKLY;BYDAY=XX"),
    ],
)
def test_runaway_repeats_are_dropped_before_expansion(expanded, event):
    found = events.parse_events(feed(event, GOOD), *TUESDAY)
    assert [e.title for e in found] == ["Good"] and expanded == ["Good"]


@pytest.mark.parametrize(
    "rule, first",
    [
        ("FREQ=HOURLY;INTERVAL=8", "20260101"),
        ("FREQ=DAILY;BYHOUR=9,14", "20200101"),
        ("FREQ=YEARLY;BYMONTH=11;BYMONTHDAY=24", "16041124"),  # a birthday with no year
    ],
)
def test_ordinary_repeats_are_kept(rule, first):
    assert events.parse_events(feed(repeating(rule, first)), *TUESDAY)


@pytest.mark.parametrize(
    "event",
    [
        "SUMMARY:Odd\nDTEND:20261124T110000",
        "SUMMARY:Odd\nDTSTART:20261124T090000\nDTSTART:20261124T100000\nDTEND:20261124T110000",
        "SUMMARY:Odd\nDTSTART:soon\nDTEND:20261124T110000",
        "SUMMARY:Odd\nDTSTART;VALUE=PERIOD:20261124T090000Z/PT1H",
    ],
)
def test_events_without_one_start_are_skipped(expanded, event):
    found = events.parse_events(feed(event, GOOD), *TUESDAY)
    assert [e.title for e in found] == ["Good"]


def test_unexpected_expansion_failure_skips_only_that_calendar(tmp_path):
    bad = feed("SUMMARY:Odd\nDTSTART:20261124T090000\nDURATION:P999999999D", GOOD)
    with pytest.raises(events.CalendarError):
        events.parse_events(bad, *TUESDAY)
    (tmp_path / "bad.ics").write_text(bad, encoding="utf-8")
    (tmp_path / "good.ics").write_text(feed(GOOD), encoding="utf-8")
    warnings = []
    found = events.load_events(
        [str(tmp_path / "bad.ics"), str(tmp_path / "good.ics")], *TUESDAY, warn=warnings.append
    )
    assert [e.title for e in found] == ["Good"]
    assert len(warnings) == 1 and "calendar 1 skipped" in warnings[0]

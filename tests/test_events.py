from datetime import UTC, date, datetime, timedelta

import icalendar
import pytest

from outfit_agent import events, http
from outfit_agent.web_calendars import CalendarInputError, read_upload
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


def zoned(tzid: str, standard: str, first: str = "16010101T020000", offset: str = "-0100") -> str:
    """A feed with a class at 10:00 in a custom timezone, Outlook style: the Windows epoch as
    the first change, and summer an hour ahead of winter."""
    zone = f"""BEGIN:VTIMEZONE
TZID:{tzid}
BEGIN:STANDARD
DTSTART:{first}
TZOFFSETFROM:+0000
TZOFFSETTO:{offset}
{standard}
END:STANDARD
BEGIN:DAYLIGHT
DTSTART:{first}
TZOFFSETFROM:{offset}
TZOFFSETTO:+0000
RRULE:FREQ=YEARLY;BYDAY=2SU;BYMONTH=3
END:DAYLIGHT
END:VTIMEZONE
"""
    event = f"SUMMARY:Class\nDTSTART;TZID={tzid}:20261124T100000\nDURATION:PT1H"
    return feed(event).replace("BEGIN:VEVENT", zone + "BEGIN:VEVENT", 1)


@pytest.fixture
def zones_built(monkeypatch):
    """TZIDs icalendar builds a timezone for. Each is a plain UTC, so a regression fails, not
    hangs. Use a TZID no other test does: icalendar keeps them for the whole process."""
    built = []

    def to_tz(zone, *args, **kwargs):
        built.append(str(zone["TZID"]))
        return UTC

    monkeypatch.setattr(icalendar.Timezone, "to_tz", to_tz)
    return built


@pytest.mark.parametrize(
    "rule",
    [
        "RRULE:FREQ=YEARLY;INTERVAL=0",
        "RRULE:FREQ=YEARLY;INTERVAL=-1",
        "RRULE:FREQ=SECONDLY",
        "RRULE:FREQ=MINUTELY;COUNT=2",
        "RRULE:FREQ=HOURLY;INTERVAL=9000",
        "RRULE:FREQ=YEARLY\nRRULE:FREQ=SECONDLY",
        "RRULE:FREQ=YEARLY\nEXRULE:FREQ=SECONDLY",
        "rrule:freq=secondly",
        "COMMENT:x\u2028RRULE:FREQ=SECONDLY",  # a line break to the timezone reader only
        f"RRULE:FREQ=DAILY;BYMINUTE={','.join(map(str, range(60)))}",
    ],
)
def test_runaway_timezone_rules_are_refused_before_use(zones_built, rule):
    text = zoned("Runaway Zone", rule)
    with pytest.raises(events.CalendarError):
        events.parse_events(text, *TUESDAY)
    with pytest.raises(CalendarInputError):  # an upload is parsed too, in the same process
        read_upload("feed.ics", text.encode())
    assert zones_built == []


def test_a_runaway_timezone_does_not_reach_a_later_feed(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(icalendar.Timezone, "to_tz", lambda *args, **kwargs: UTC)
        with pytest.raises(events.CalendarError):
            events.parse_events(zoned("Shared Zone", "RRULE:FREQ=SECONDLY"), *TUESDAY, UTC)
    good = zoned("Shared Zone", "RRULE:FREQ=YEARLY;BYDAY=1SU;BYMONTH=11")
    assert [e.when() for e in events.parse_events(good, *TUESDAY, UTC)] == ["11:00-12:00"]


@pytest.mark.parametrize(
    "tzid, standard, first",
    [
        ("Outlook Zone", "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=1SU;BYMONTH=11", "16010101T020000"),
        ("Exchange Zone", "RRULE:FREQ=YEARLY;BYDAY=1SU;BYMONTH=11", "00010101T000000"),
        ("Google Zone", "TZNAME:EST\nRRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU", "19701101T020000"),
        (
            "Apple Zone",
            "RRULE:FREQ=YEARLY;UNTIL=20301103T060000Z;BYMONTH=11",
            "20071104T020000",
        ),
        ("Dated Zone", "RDATE:20261101T020000", "20251102T020000"),
        ("Fixed Zone", "TZNAME:X", "20261101T020000"),
    ],
)
def test_ordinary_custom_timezones_are_kept(tzid, standard, first):
    found = events.parse_events(zoned(tzid, standard, first), *TUESDAY, UTC)
    assert [e.when() for e in found] == ["11:00-12:00"]


def test_each_feed_uses_its_own_definition_of_a_shared_custom_timezone():
    """Two feeds both call their zone "Custom": one at UTC-1, one at UTC-5. Each 10:00 class must
    land at that feed's own offset, whichever was parsed first."""
    rule = "RRULE:FREQ=YEARLY;BYDAY=1SU;BYMONTH=11"
    west = events.parse_events(zoned("Custom", rule, offset="-0100"), *TUESDAY, UTC)
    east = events.parse_events(zoned("Custom", rule, offset="-0500"), *TUESDAY, UTC)
    assert [e.start for e in west] == [datetime(2026, 11, 24, 11, 0, tzinfo=UTC)]
    assert [e.start for e in east] == [datetime(2026, 11, 24, 15, 0, tzinfo=UTC)]

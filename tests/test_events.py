from concurrent.futures import ThreadPoolExecutor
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


def test_control_characters_in_titles_and_locations_become_spaces():
    text = ICS.replace("CS 2102 Lecture", "CS\x002102\x1b\x07Lecture\x7f")
    text = text.replace("Science Hall 120", "Science\x00Hall\x85120")
    lecture = events.parse_events(text, date(2026, 11, 24), date(2026, 11, 25))[0]
    assert (lecture.title, lecture.location) == ("CS 2102 Lecture", "Science Hall 120")


def test_events_from_any_source_have_no_control_characters():
    event = events.Event("Team\x00lunch\n", date(2026, 11, 24), None, "Cafe\x1b 9")
    assert (event.title, event.location) == ("Team lunch", "Cafe 9")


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
    hangs."""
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


WINTER = "RRULE:FREQ=YEARLY;BYDAY=1SU;BYMONTH=11"


def times(text: str) -> list[str]:
    return [e.when() for e in events.parse_events(text, *TUESDAY, UTC)]


@pytest.mark.parametrize("tzid", ["Custom", "/example.com/Custom", "Eastern Standard Time"])
def test_each_feed_uses_its_own_timezone_definition(tzid):
    west_1, west_5 = (zoned(tzid, WINTER, offset=offset) for offset in ("-0100", "-0500"))
    assert times(west_1) == ["11:00-12:00"]
    assert times(west_5) == ["15:00-16:00"]
    assert times(west_1) == ["11:00-12:00"]


def test_a_timezone_defined_after_its_events_is_the_feeds_own():
    assert times(zoned("Late Zone", WINTER)) == ["11:00-12:00"]
    text = zoned("Late Zone", WINTER, offset="-0500")
    start, end = text.index("BEGIN:VTIMEZONE"), text.index("BEGIN:VEVENT")
    late = (text[:start] + text[end:]).replace("END:VCALENDAR", text[start:end] + "END:VCALENDAR")
    assert times(late) == ["15:00-16:00"]


def test_an_undefined_timezone_is_not_taken_from_an_earlier_feed():
    assert times(zoned("Private Zone", WINTER)) == ["11:00-12:00"]
    text = feed("SUMMARY:Class\nDTSTART;TZID=Private Zone:20261124T100000\nDURATION:PT1H")
    assert times(text) == ["10:00-11:00"]  # floating, as for any unknown timezone


def test_repeats_and_exceptions_use_the_feeds_own_timezone():
    assert times(zoned("Repeat Zone", WINTER)) == ["11:00-12:00"]
    text = zoned("Repeat Zone", WINTER, offset="-0500").replace(
        "DTSTART;TZID=Repeat Zone:20261124T100000",
        "DTSTART;TZID=Repeat Zone:20261122T100000\nRRULE:FREQ=DAILY;COUNT=5\n"
        "RDATE;TZID=Repeat Zone:20261124T120000,20261124T140000\n"
        "EXDATE;TZID=Repeat Zone:20261124T100000",
    )
    assert times(text) == ["17:00-18:00", "19:00-20:00"]


def test_a_bare_date_in_a_custom_timezone_starts_at_its_midnight():
    text = zoned("Date Zone", WINTER, offset="-0500").replace("20261124T100000", "20261124")
    assert times(text) == ["05:00-06:00"]


def test_feeds_parsed_at_once_keep_their_own_timezones():
    texts = [zoned("Busy Zone", WINTER, offset=f"-0{n}00") for n in range(1, 9)] * 5
    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(times, texts))
    assert found == [[f"{10 + n}:00-{11 + n}:00"] for n in range(1, 9)] * 5


def test_a_known_timezone_name_keeps_the_standard_rules():
    # Outlook and Google also define the timezones they name, sometimes only for this year.
    assert times(zoned("America/New_York", WINTER)) == ["15:00-16:00"]


def test_active_hours_clip_an_event_from_the_day_before_to_today():
    shift = events.Event("Shift", datetime(2026, 11, 23, 18, 0), datetime(2026, 11, 24, 12, 0))
    assert events.active_hours([shift], (7, 22), TUESDAY[0]) == (0, 22)
    assert events.active_hours([shift], (7, 22), date(2026, 11, 23)) == (7, 23)
    long_haul = events.Event("Trip", datetime(2026, 11, 23, 9, 0), datetime(2026, 11, 25, 9, 0))
    assert events.active_hours([long_haul], (7, 22), TUESDAY[0]) == (0, 23)

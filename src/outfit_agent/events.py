"""Calendar events for a day (or a trip) from private ICS feed URLs or local .ics files."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from functools import cache
from pathlib import Path
from zoneinfo import available_timezones

import icalendar
import recurring_ical_events
from icalendar.parser.ical.calendar import CalendarIcalParser

from . import http

# Control characters break a CLI's arguments (NUL) or a terminal (escape codes).
_BLANKS = re.compile(r"[\s\x00-\x1f\x7f-\x9f]+")


@dataclass
class Event:
    title: str
    start: datetime | date
    end: datetime | date | None
    location: str = ""

    def __post_init__(self) -> None:
        self.title = _BLANKS.sub(" ", self.title).strip()
        self.location = _BLANKS.sub(" ", self.location).strip()

    @property
    def all_day(self) -> bool:
        return not isinstance(self.start, datetime)

    def when(self) -> str:
        if self.all_day:
            return "all day"
        text = self.start.strftime("%H:%M")  # type: ignore[union-attr]
        if isinstance(self.end, datetime):
            text += f"-{self.end.strftime('%H:%M')}"
        return text

    def line(self) -> str:
        where = f" @ {self.location}" if self.location else ""
        return f"{self.when()} {self.title}{where}"


class CalendarError(RuntimeError):
    pass


def _local(value, tz: tzinfo | None):
    """Aware datetimes in the user's timezone (the machine's if tz is None); floating times
    and dates unchanged."""
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(tz)
    return value


def _midnight(day: date, tz: tzinfo | None) -> datetime:
    moment = datetime.combine(day, time())
    return moment.replace(tzinfo=tz) if tz else moment.astimezone()


# A late event's tail this short doesn't count for the next day.
LATE_TAIL = timedelta(hours=6)


def over_by_morning(begin: datetime, finish: datetime, day: date) -> bool:
    """Whether a timed event from before `day` was over by early that day, like last night's
    party running past midnight. Times are in the user's timezone, so clock times count."""
    tail = finish.replace(tzinfo=None) - datetime.combine(day, time())
    return begin.date() < day and tail <= LATE_TAIL


# The expander walks every repeat from an event's first day, so a rule is judged by how many
# repeats that is. This allows hourly for over 5 years and daily for over 130.
MAX_REPEATS = 50_000


def _runaway(rule: icalendar.vRecur, first: date, end: date) -> bool:
    """Whether expanding a repeat rule up to `end` would never finish or take too long."""
    freq = str(rule.get("FREQ", [""])[0]).upper()
    intervals = rule.get("INTERVAL", [1])
    if min(intervals) < 1 or freq in ("SECONDLY", "MINUTELY"):
        return True
    if freq == "HOURLY" and "BYSETPOS" in rule:
        return True  # an unreachable position is searched for hour by hour until year 9999
    repeats = float((end - first).days)
    if freq == "HOURLY":
        repeats *= 24 / intervals[0]
    elif freq == "DAILY":
        repeats /= intervals[0]
    else:
        repeats /= 7  # roughly weekly; yearly birthdays may start in 1604
    parts = ("BYMINUTE", "BYSECOND") if freq == "HOURLY" else ("BYHOUR", "BYMINUTE", "BYSECOND")
    for part in parts:
        repeats *= len(rule.get(part, [None]))
    return repeats > MAX_REPEATS


def _expandable(comp: icalendar.Component, end: date) -> bool:
    """False for an event with no single start, or with an unreadable or runaway repeat rule."""
    if comp.name != "VEVENT":
        return True
    # A repeated property is a list, and an unreadable one is a type that raises when used.
    dtstart = comp.get("DTSTART")
    if not isinstance(dtstart, icalendar.vDDDTypes) or not isinstance(dtstart.dt, date):
        return False
    first = dtstart.dt
    if isinstance(first, datetime):
        first = first.date()
    rules = comp.get("RRULE", [])
    return not any(
        not isinstance(rule, icalendar.vRecur) or _runaway(rule, first, end)
        for rule in (rules if isinstance(rules, list) else [rules])
    )


# Timezone rules are judged over these dates wherever they start: Outlook's begin in 1601 or year 1.
ZONE_SPAN = (date(1601, 1, 1), date(2100, 1, 1))


def _check_zone(zone: icalendar.Component) -> None:
    """ValueError for a timezone whose repeat rule would hang any time lookup in it."""
    for line in zone.content_lines():
        if len(line.splitlines()) > 1:  # icalendar's timezone reader would see a second property
            raise ValueError("line break inside a timezone property")
        name, _, value = line.partition(":")
        if name.split(";")[0].upper() not in ("RRULE", "EXRULE"):
            continue
        rule = icalendar.vRecur.from_ical(value)
        if str(rule.get("FREQ", [""])[0]).upper() == "HOURLY" or _runaway(rule, *ZONE_SPAN):
            raise ValueError("timezone with a runaway repeat rule")


@cache
def _standard_zones() -> set[str]:
    return available_timezones()


# A date with no time, alone or in a list or period.
BARE_DATE = re.compile(r"(?<![^,/])([0-9]{8})(?![^,/])")


class _Parser(CalendarIcalParser):
    """Keeps the timezones a feed defines to that feed. icalendar would keep them for the whole
    process by TZID, first definition wins, so one feed's would be used for another's events."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        # Kept when icalendar parses a second time, for timezones defined after their events.
        self._zones: dict[str, tzinfo] = {}

    def handle_end_component(self, vals: str) -> None:
        zone = self.component
        if vals.upper() != "VTIMEZONE" or zone is None:
            super().handle_end_component(vals)
            return
        _check_zone(zone)  # before anything looks up a time in it
        if isinstance(zone, icalendar.Timezone) and "TZID" in zone:
            tzid = str(zone["TZID"]).strip("/")
            if tzid not in _standard_zones() and tzid not in self._zones:
                self._zones[tzid] = zone.to_tz(lookup_tzid=False)
        # The name only tells icalendar to store the timezone for the process, so leave it out.
        super().handle_end_component("")

    def parse_and_add_property(self, name, params, val, tzid, line) -> None:
        zone = self._zones.get(tzid.strip("/")) if isinstance(tzid, str) else None
        if zone is not None:
            # icalendar takes a timezone object in place of the TZID, except for bare dates,
            # which it reads as midnight.
            tzid, val = zone, BARE_DATE.sub(r"\1T000000", val)
        super().parse_and_add_property(name, params, val, tzid, line)


class _Calendar(icalendar.Calendar):
    @classmethod
    def _get_ical_parser(cls, st):
        return _Parser(st, cls._get_component_factory(), cls.types_factory)


def parse_calendar(ics_text: str) -> icalendar.Component:
    """The calendar in untrusted ICS text, its times read with its own timezones; use this,
    never icalendar's own `from_ical`. Raises ValueError for a runaway timezone, or
    whatever icalendar raises for bad text."""
    return _Calendar.from_ical(ics_text)


def parse_events(ics_text: str, start: date, end: date, tz: tzinfo | None = None) -> list[Event]:
    """Events overlapping [start, end) in the user's timezone, with recurring events (weekly
    classes) expanded. Zero-length timed events (Canvas assignment due times, reminders) and
    the tail of last night's late events are skipped, and so are events with no single start or
    a repeat rule too costly to expand. Any other failure, including a runaway timezone rule, is
    a CalendarError."""
    try:
        cal = parse_calendar(ics_text.lstrip("\ufeff"))  # drop a UTF-8 BOM
    except Exception as e:  # feeds are untrusted and the parser's failures are open-ended
        raise CalendarError(f"not a valid calendar file: {e}") from e
    try:
        return _expand(cal, start, end, tz)
    except Exception as e:  # same for the expander: KeyError, OverflowError, ...
        raise CalendarError(f"could not read the calendar's events: {e}") from e


def _expand(cal: icalendar.Component, start: date, end: date, tz: tzinfo | None) -> list[Event]:
    for parent in cal.walk():
        parent.subcomponents = [c for c in parent.subcomponents if _expandable(c, end)]
    lo, hi = _midnight(start, tz), _midnight(end, tz)
    found = recurring_ical_events.of(cal, skip_bad_series=True).between(lo, hi)
    events = []
    for comp in found:
        if str(comp.get("STATUS", "")).upper() == "CANCELLED":
            continue
        dtstart = comp.get("DTSTART")
        if dtstart is None:
            continue
        begin = _local(dtstart.dt, tz)
        dtend = comp.get("DTEND")
        finish = _local(dtend.dt, tz) if dtend is not None else None
        if isinstance(begin, datetime) and (finish is None or finish == begin):
            continue
        if isinstance(begin, datetime) and isinstance(finish, datetime):
            if over_by_morning(begin, finish, start):
                continue
        title = str(comp.get("SUMMARY", "") or "(no title)")
        location = str(comp.get("LOCATION", "") or "")
        events.append(Event(title=title, start=begin, end=finish, location=location))
    return sorted(events, key=_sort_key)


def _sort_key(event: Event):
    if event.all_day:
        return (0, event.start.isoformat(), event.title)
    start = event.start.replace(tzinfo=None)  # type: ignore[union-attr]
    return (1, start.isoformat(), event.title)


def _read_source(source: str, fetch: Callable[[str], str]) -> str:
    if re.match(r"(?i)^(https?|webcal)://", source):
        return fetch(re.sub(r"(?i)^webcal://", "https://", source))
    path = Path(source).expanduser()
    if not path.is_file():  # don't echo the entry: it may be a mangled secret link
        raise CalendarError("not an http(s)/webcal link or an existing .ics file")
    return path.read_text(encoding="utf-8-sig", errors="replace")


def load_events(
    sources: list[str],
    start: date,
    end: date,
    fetch: Callable[[str], str] = http.get_text,
    cache=None,
    warn: Callable[[str], None] = lambda msg: None,
    tz: tzinfo | None = None,
) -> list[Event]:
    """Events from every source; a feed that fails falls back to its last good copy."""
    events: list[Event] = []
    for n, source in enumerate(sources, 1):
        key = "ics:" + hashlib.sha256(source.encode()).hexdigest()[:16]  # never store the URL
        try:
            text = _read_source(source, fetch)
            parsed = parse_events(text, start, end, tz)
            if cache is not None:
                cache.cache_set(key, text)
        except (http.FetchError, CalendarError, OSError) as e:
            old = cache.cache_get(key) if cache is not None else None
            if not old:
                warn(f"calendar {n} skipped: {e}")
                continue
            try:
                parsed = parse_events(old, start, end, tz)
            except CalendarError:
                warn(f"calendar {n} skipped: {e}")
                continue
            warn(f"calendar {n} unreachable ({e}); using the last copy")
        events.extend(parsed)
    return sorted(_dedupe(events), key=_sort_key)


def _dedupe(events: list[Event]) -> list[Event]:
    seen, out = set(), []
    for e in events:
        key = (e.title.lower(), str(e.start))
        if key not in seen:
            seen.add(key)
            out.append(e)
    return out


def day_events(sources: list[str], day: date, **kwargs) -> list[Event]:
    return load_events(sources, day, day + timedelta(days=1), **kwargs)


def active_hours(
    events: list[Event], default: tuple[int, int], day: date | None = None
) -> tuple[int, int]:
    """The hours to summarize weather for: the default day, stretched to cover events. Given the
    day, an event that began earlier or ends later counts only for its hours on that day."""
    start, end = default
    for e in events:
        if e.all_day:
            continue
        begins = e.start.date()  # type: ignore[union-attr]
        today = day or begins
        start = min(start, 0 if begins < today else max(0, e.start.hour - 1))  # type: ignore[union-attr]
        if isinstance(e.end, datetime):
            end_hour = e.end.hour if e.end.date() <= today else 23
            end = max(end, min(23, end_hour + 1))
    return start, end

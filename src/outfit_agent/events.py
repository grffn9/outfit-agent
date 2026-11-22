"""Calendar events for a day (or a trip) from private ICS feed URLs or local .ics files."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from pathlib import Path

import icalendar
import recurring_ical_events

from . import http


@dataclass
class Event:
    title: str
    start: datetime | date
    end: datetime | date | None
    location: str = ""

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


def parse_events(ics_text: str, start: date, end: date, tz: tzinfo | None = None) -> list[Event]:
    """Events overlapping [start, end) in the user's timezone, with recurring events (weekly
    classes) expanded. Zero-length timed events (Canvas assignment due times, reminders) and
    the tail of last night's late events are skipped."""
    try:
        cal = icalendar.Calendar.from_ical(ics_text.lstrip("﻿"))  # drop a UTF-8 BOM
    except ValueError as e:
        raise CalendarError(f"not a valid calendar file: {e}") from e
    lo, hi = _midnight(start, tz), _midnight(end, tz)
    try:
        found = list(recurring_ical_events.of(cal, skip_bad_series=True).between(lo, hi))
    except (ValueError, TypeError) as e:
        raise CalendarError(f"could not read the calendar's events: {e}") from e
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
            first = lo.replace(tzinfo=None) if begin.tzinfo is None else lo
            if begin < first and finish - first <= timedelta(hours=6):
                continue  # last night's party running past midnight
        title = re.sub(r"\s+", " ", str(comp.get("SUMMARY", "") or "(no title)")).strip()
        location = re.sub(r"\s+", " ", str(comp.get("LOCATION", "") or "")).strip()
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


def active_hours(events: list[Event], default: tuple[int, int]) -> tuple[int, int]:
    """The hours to summarize weather for: the default day, stretched to cover events."""
    start, end = default
    for e in events:
        if e.all_day:
            continue
        start = min(start, max(0, e.start.hour - 1))  # type: ignore[union-attr]
        if isinstance(e.end, datetime):
            end_hour = e.end.hour if e.end.date() == e.start.date() else 23  # type: ignore[union-attr]
            end = max(end, min(23, end_hour + 1))
    return start, end

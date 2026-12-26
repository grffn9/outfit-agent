"""Trip packing in `outfit web`: plan a trip (destination, dates, plans, carry-on or not) from
the user's own closet, preferences and AI keys, and keep it to revisit, all per user.

This reuses the CLI's trip logic:

- the destination is looked up with `weather.geocode`, and the trip's weather comes from
  `weather.trip_weather`: the Open-Meteo forecast for days within its 16-day horizon (today and
  the 15 days after) and the median of the same dates in past years from the Open-Meteo archive
  for days beyond it, so a trip more than 16 days out is planned on typical weather;
- the plan comes from `pack.plan_trip`, which checks every model answer with `check_plan`
  (closet IDs only, trip days only, everything worn is packed or worn on the way) and falls
  back to the offline rules (`pack.rules_plan`) when no key gives a usable answer;
- what the user types is cleaned before it reaches a prompt, and the trip's style goes through
  `recommend.clean_style`.

Trips live in the user's own `closet.db` (table `web_trips`) and are addressed by random refs,
so another user's trip URL is simply not found (404). Only the requesting user's own decrypted
keys are used (`web_ai.user_chain`), and they are redacted from logs while in use.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta

from . import http, weather
from .access import Identity
from .db import Closet
from .http import FetchError
from .items import Item
from .pack import Trip, TripDay, TripPlan, plan_trip
from .recommend import MAX_STYLE, clean_style
from .secrets_box import SecretRedactingFilter
from .web_ai import ProviderCatalog, UserCredential, user_chain
from .web_store import UserContext, UserStorage, WebStorage

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS web_trips (
    ref TEXT PRIMARY KEY,
    destination TEXT NOT NULL,
    place TEXT NOT NULL DEFAULT '',
    start_day TEXT NOT NULL,
    end_day TEXT NOT NULL,
    plans TEXT NOT NULL DEFAULT '',
    carry_on INTEGER NOT NULL DEFAULT 0,
    style TEXT NOT NULL DEFAULT '',
    weather TEXT NOT NULL DEFAULT '[]',
    plan TEXT NOT NULL DEFAULT '{}',
    created TEXT NOT NULL
);
"""

PACK_STATUSES = ("available", "laundry")  # what can come along, as the CLI counts it
MAX_DESTINATION = 100
MAX_PLANS = 500
MAX_DAYS = 31  # as in `outfit pack`
MAX_TRIPS = 50  # shown on the trips page, newest first
FORECAST_DAYS = weather.FORECAST_HORIZON + 1  # today and the days after it Open-Meteo forecasts
_REF = re.compile(r"[0-9a-f]{16}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
NO_KEY_NOTE = (
    "No personal AI key is saved, so the offline rules packed this. Add one under AI keys for "
    "packing that reads your plans."
)
KEY_ERROR_NOTE = (
    "Your saved AI keys couldn't be read with this server's APP_SECRET_KEY, so the offline rules "
    "packed this. Re-save them under AI keys to use AI packing."
)
FAILED_NOTE = "Your AI keys didn't give a usable answer, so the offline rules packed this."
NO_WEATHER_NOTE = (
    "The weather for these dates was unavailable, so this plan doesn't account for it."
)
SOME_WEATHER_NOTE = (
    "There was no weather for {days}, so this plan doesn't account for it on those days."
)


class TripInputError(ValueError):
    """Something the user typed can't be used; `field` names the form control."""

    def __init__(self, message: str, field: str = "", status: int = 422):
        super().__init__(message)
        self.message = message
        self.field = field
        self.status = status


class TripNotFoundError(LookupError):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _new_ref() -> str:
    return secrets.token_hex(8)


def one_line(value: object, limit: int, name: str, label: str) -> str:
    text = " ".join(_CONTROL.sub(" ", str(value or "")).split())
    if len(text) > limit:
        raise TripInputError(f"{label} must be {limit} characters or fewer.", name)
    return text


def parse_trip_day(value: object, name: str, label: str) -> date:
    text = str(value or "").strip()
    if not text:
        raise TripInputError(f"Enter the {label.lower()} date.", name)
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise TripInputError(
            f"Enter the {label.lower()} date as YYYY-MM-DD, not '{text[:20]}'.", name
        ) from None


def check_dates(start: date, end: date, today: date) -> None:
    if start < today:
        raise TripInputError("The trip has to start today or later.", "start")
    if end < start:
        raise TripInputError("The trip has to end on or after the day it starts.", "end")
    if (end - start).days + 1 > MAX_DAYS:
        raise TripInputError(f"Trips are limited to {MAX_DAYS} days.", "end")


def weather_basis(days: list[weather.DayWeather]) -> str:
    """'forecast', 'typical' (past years), 'mixed', or '' for no weather."""
    kinds = {d.typical for d in days}
    if not kinds:
        return ""
    if kinds == {True}:
        return "typical"
    if kinds == {False}:
        return "forecast"
    return "mixed"


# ---- what's stored ---------------------------------------------------------------------------


@dataclass
class SavedTrip:
    ref: str
    destination: str
    place: str
    start: date
    end: date
    plans: str
    carry_on: bool
    style: str
    weather: list[weather.DayWeather]
    plan: TripPlan
    created: str
    notes: list[str] = field(default_factory=list)

    @property
    def basis(self) -> str:
        return weather_basis(self.weather)

    def weather_on(self, day: str) -> weather.DayWeather | None:
        for w in self.weather:
            if w.day == day:
                return w
        return None

    def dates(self) -> list[date]:
        return [self.start + timedelta(days=i) for i in range((self.end - self.start).days + 1)]


def _plan_json(plan: TripPlan, notes: list[str]) -> str:
    return json.dumps(
        {
            "pack": plan.pack,
            "wear_travel": plan.wear_travel,
            "days": [asdict(d) for d in plan.days],
            "missing": plan.missing,
            "tips": plan.tips,
            "source": plan.source,
            "notes": notes,
        }
    )


def _strings(value: object) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


def _plan_from(raw: str, trip: Trip) -> tuple[TripPlan, list[str]]:
    data = json.loads(raw or "{}")
    days = [
        TripDay(str(d.get("day", "")), _strings(d.get("items")), str(d.get("note", "")))
        for d in data.get("days", [])
        if isinstance(d, dict)
    ]
    plan = TripPlan(
        destination=trip.destination,
        start=trip.start,
        end=trip.end,
        pack=_strings(data.get("pack")),
        wear_travel=_strings(data.get("wear_travel")),
        days=days,
        missing=_strings(data.get("missing")),
        tips=_strings(data.get("tips")),
        source=str(data.get("source", "")),
        style=trip.style,
    )
    return plan, _strings(data.get("notes"))


def _weather_json(days: list[weather.DayWeather]) -> str:
    return json.dumps([asdict(d) for d in days])


def _weather_from(raw: str, units: str) -> list[weather.DayWeather]:
    out = []
    for d in json.loads(raw or "[]"):
        if not isinstance(d, dict):
            continue
        try:
            day = weather.DayWeather(**d)
        except TypeError:
            continue  # a stored shape this version doesn't know
        day.units = units
        out.append(day)
    return out


# ---- one user's trips ------------------------------------------------------------------------


class UserTrips:
    """One verified user's trips (see the module docstring)."""

    def __init__(
        self,
        store: UserStorage,
        catalog: ProviderCatalog,
        *,
        weather_get: weather.Getter | None = None,
        llm_post: Callable[..., bytes] | None = None,
        redactor: SecretRedactingFilter | None = None,
    ):
        self.store = store
        self.catalog = catalog
        self.weather_get = weather_get or http.get_json
        self.llm_post = llm_post
        self.redactor = redactor

    @property
    def owner(self) -> str:
        return self.store.owner

    @contextmanager
    def _db(self) -> Iterator[Closet]:
        self.store.ensure_dirs()
        closet = Closet(self.store.db_path)
        try:
            closet.conn.executescript(SCHEMA)
            closet.conn.commit()
            yield closet
        finally:
            closet.close()

    def context(self) -> UserContext:
        return self.store.context()

    def items_by_id(self) -> dict[str, Item]:
        if not self.store.db_path.is_file():
            return {}
        with self._db() as closet:
            return {it.id: it for it in closet.items(None)}

    def _credentials(self) -> tuple[list[UserCredential], bool]:
        try:
            return self.store.credentials(), False
        except Exception as e:  # a key saved under another APP_SECRET_KEY can't be read
            log.warning("Saved AI keys could not be decrypted (%s); using offline rules", e)
            return [], True

    def _guard(self, keys: list[UserCredential]) -> AbstractContextManager:
        if self.redactor is None or not keys:
            return nullcontext()
        return self.redactor.protect(*(k.api_key for k in keys))

    def _place(self, destination: str, country: str) -> weather.Place:
        key = weather.place_key(destination, country)
        with self._db() as closet:
            cached = closet.cache_get(key)
        if cached:
            return weather.Place(**cached)
        place = weather.geocode(destination, country, self.weather_get)
        with self._db() as closet:
            closet.cache_set(key, place.__dict__)
        return place

    def _weather(
        self, context: UserContext, destination: str, start: date, end: date, today: date
    ) -> tuple[str, list[weather.DayWeather], str]:
        """(the place name, one DayWeather per trip day it could find, a note when some or all
        days have no weather). Forecast within the 16-day horizon, past years' weather beyond it."""
        try:
            place = self._place(destination, context.country or "US")
        except (weather.WeatherError, FetchError, KeyError, IndexError, TypeError, ValueError) as e:
            log.info("Trip destination lookup failed: %s", type(e).__name__)
            return "", [], NO_WEATHER_NOTE
        try:
            days = weather.trip_weather(
                place, start, end, today, self.weather_get, units=context.units
            )
        except (weather.WeatherError, FetchError, KeyError, IndexError, TypeError, ValueError) as e:
            log.info("Trip weather unavailable: %s", type(e).__name__)
            return place.name, [], NO_WEATHER_NOTE
        if not days:
            return place.name, [], NO_WEATHER_NOTE
        missing = weather.missing_days_text(days, start, end)
        if not missing:
            return place.name, days, ""
        log.info("Trip weather is missing some days")
        return place.name, days, SOME_WEATHER_NOTE.format(days=missing)

    def plan(self, raw: dict[str, object]) -> SavedTrip:
        """Plan a trip from the trip form and save it."""
        destination = one_line(raw.get("destination"), MAX_DESTINATION, "destination", "Where")
        if not destination:
            raise TripInputError("Enter where you're going, like Burlington, VT.", "destination")
        start = parse_trip_day(raw.get("start"), "start", "Start")
        end = parse_trip_day(raw.get("end"), "end", "End")
        plans = one_line(raw.get("plans"), MAX_PLANS, "plans", "Plans")
        carry_on = str(raw.get("carry_on") or "").strip().lower() in ("1", "on", "yes", "true")
        context = self.context()
        style = (
            clean_style(one_line(raw.get("style"), MAX_STYLE, "style", "Style")) or context.style
        )
        today = context.today()
        check_dates(start, end, today)
        with self._db() as closet:
            items = closet.items(PACK_STATUSES)
            history = closet.history(start)
        if not items:
            raise TripInputError(
                "Your closet has nothing available to pack yet. Add some clothes first.",
                status=409,
            )
        place, days, weather_note = self._weather(context, destination, start, end, today)
        trip = Trip(
            destination=place or destination,
            start=start,
            end=end,
            plans=plans,
            carry_on=carry_on,
            weather=days,
            profile=context.profile_text(),
            style=style,
            feels_shift=context.preferences.feels_shift(),
            colors=context.preferences.color_list(),
        )
        keys, key_error = self._credentials()
        chain, skipped = user_chain(
            keys, self.catalog, post=self.llm_post, email=self.store.shared_ai_email
        )
        with self._guard(keys):
            plan = plan_trip(trip, items, history, chain)
        notes: list[str] = []
        if plan.source == "rules":
            if key_error and not self.store.profile_down:
                notes.append(KEY_ERROR_NOTE)
            elif chain is None:
                note = self.store.profile_note(
                    "the offline rules packed this", "for packing that reads your plans"
                )
                notes.append(note or NO_KEY_NOTE)
            else:
                notes += [FAILED_NOTE, *self.store.outage_notes()]
        if skipped:
            notes.append(f"Skipped saved providers that can't be used here: {', '.join(skipped)}.")
        if weather_note:
            notes.append(weather_note)
        # Keep what helps the user (what the offline rules couldn't cover); model errors stay in
        # the logs.
        for warning in plan.warnings:
            if warning.startswith("the offline rules"):
                notes.append(f"{warning[0].upper()}{warning[1:]}.")
            else:
                log.info("Trip plan note: %s", warning)
        saved = SavedTrip(
            ref=_new_ref(),
            destination=destination,
            place=place,
            start=start,
            end=end,
            plans=plans,
            carry_on=carry_on,
            style=style,
            weather=days,
            plan=plan,
            created=_now(),
            notes=notes,
        )
        with self._db() as closet:
            closet.conn.execute(
                "INSERT INTO web_trips (ref, destination, place, start_day, end_day, plans, "
                "carry_on, style, weather, plan, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    saved.ref,
                    destination,
                    place,
                    start.isoformat(),
                    end.isoformat(),
                    plans,
                    1 if carry_on else 0,
                    style,
                    _weather_json(days),
                    _plan_json(plan, notes),
                    saved.created,
                ),
            )
            closet.conn.commit()
        return saved

    @staticmethod
    def _trip_from(row: sqlite3.Row, units: str) -> SavedTrip:
        start, end = date.fromisoformat(row["start_day"]), date.fromisoformat(row["end_day"])
        trip = Trip(
            destination=row["place"] or row["destination"],
            start=start,
            end=end,
            style=row["style"],
        )
        plan, notes = _plan_from(row["plan"], trip)
        return SavedTrip(
            ref=row["ref"],
            destination=row["destination"],
            place=row["place"],
            start=start,
            end=end,
            plans=row["plans"],
            carry_on=bool(row["carry_on"]),
            style=row["style"],
            weather=_weather_from(row["weather"], units),
            plan=plan,
            created=row["created"],
            notes=notes,
        )

    def trip(self, ref: str) -> SavedTrip:
        if not _REF.fullmatch(ref or "") or not self.store.db_path.is_file():
            raise TripNotFoundError(ref)
        units = self.context().units
        with self._db() as closet:
            row = closet.conn.execute("SELECT * FROM web_trips WHERE ref = ?", (ref,)).fetchone()
        if row is None:
            raise TripNotFoundError(ref)
        return self._trip_from(row, units)

    def trip_count(self) -> int:
        if not self.store.db_path.is_file():
            return 0
        with self._db() as closet:
            row = closet.conn.execute("SELECT COUNT(*) FROM web_trips").fetchone()
        return int(row[0]) if row else 0

    def trips(self, limit: int | None = MAX_TRIPS, offset: int = 0) -> list[SavedTrip]:
        if not self.store.db_path.is_file():
            return []
        units = self.context().units
        sql = "SELECT * FROM web_trips ORDER BY start_day DESC, created DESC, rowid DESC"
        params: tuple[int, ...] = ()
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params = (limit, max(0, offset))
        elif offset > 0:
            sql += " LIMIT -1 OFFSET ?"
            params = (offset,)
        with self._db() as closet:
            rows = closet.conn.execute(sql, params).fetchall()
        return [self._trip_from(row, units) for row in rows]

    def delete(self, ref: str) -> None:
        if not _REF.fullmatch(ref or "") or not self.store.db_path.is_file():
            raise TripNotFoundError(ref)
        with self._db() as closet:
            gone = closet.conn.execute("DELETE FROM web_trips WHERE ref = ?", (ref,)).rowcount
            closet.conn.commit()
        if not gone:
            raise TripNotFoundError(ref)


class Trips:
    """Builds each user's `UserTrips` with the app's catalog, weather getter, model transport
    and log redactor."""

    def __init__(
        self,
        storage: WebStorage,
        catalog: ProviderCatalog,
        *,
        weather_get: weather.Getter | None = None,
        llm_post: Callable[..., bytes] | None = None,
        redactor: SecretRedactingFilter | None = None,
    ):
        self.storage = storage
        self.catalog = catalog
        self.weather_get = weather_get
        self.llm_post = llm_post
        self.redactor = redactor

    def for_user(self, identity: Identity) -> UserTrips:
        return UserTrips(
            self.storage.for_user(identity),
            self.catalog,
            weather_get=self.weather_get,
            llm_post=self.llm_post,
            redactor=self.redactor,
        )

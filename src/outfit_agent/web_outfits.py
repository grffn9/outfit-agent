"""Daily outfits in `outfit web`: on-demand picks, re-picks, picks from a subset of items, the
morning auto-pick, worn and skip logging, and history, all per user.

Outfits live in the user's own `closet.db`, in the CLI's `outfits` table (`db.Outfit`), so the
variety rules read the same history the CLI writes. `web_outfits` adds what the web needs:

- a random `ref` (16 hex characters) per outfit for its URL, so another user's outfit is simply
  not found (404), even though both databases number outfits 1, 2, 3, ...;
- how the outfit was made (morning, on demand, re-pick, from items with you, logged by hand);
- the notes shown with it (the offline rules picked it, a calendar couldn't be read), encrypted
  because they can name a calendar account, and the weather line it was picked for;
- the day's calendar events it was picked for, as display lines.

Picks read the day's events from the user's own calendars (`web_calendars`): private ICS links,
uploaded files and read-only Google or Microsoft connections. Calendar text is untrusted: it is
cleaned to short single lines, the prompt marks it as data, and the model gets no tools.

`web_morning_runs` records each local day a morning pick ran for. The scheduler and page views
both call `ensure_morning`; whichever claims the day first picks, so a day never gets two morning
picks, and a day that already has an outfit gets none. A claim is a lease with an owner token,
renewed while its pick runs: it is marked done in the same transaction that saves the outfit,
and a claim left behind by a process that stopped mid-pick expires after `MORNING_LEASE`, so the
next pass can try again. When nothing in the closet suits the morning, the claim waits for a
closet change or `MORNING_RETRY`, whichever comes first; only a day with an outfit is done.
When the only keys a user could have are in an AI profile that can't be reached, the morning waits
for it for up to `MORNING_PROFILE_WAIT` before the offline rules pick.

The scheduler (`Outfits.loop`) only picks for accounts the app still lets in (the Access email
allowlist, or the development identity). Each pass checks who is due without any network calls,
then runs those picks on a few daemon worker threads, so one slow forecast or provider doesn't
hold up everyone else's morning. On shutdown (`Outfits.close`) nothing new is queued, running
picks start no new provider or weather requests, and the app waits a bounded time for them.

Every pick is saved only if the day's outfit and the chosen items are as they were when the pick
began: a skip, a "Wore this", another pick or an item moved to the laundry while the provider was
answering makes the save a conflict (409) instead of overwriting it. A day logged as worn is
never replaced by a pick; only "Log what I actually wore" changes it.

Every model answer goes through `recommend.suggest`, which checks it with `check_answer` against
the items offered and falls back to the offline rules. Only the requesting user's own decrypted
keys are used (`web_ai.user_chain`), and they are redacted from logs while in use.
"""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Collection, Iterator, Sequence
from concurrent.futures import Future
from concurrent.futures import wait as wait_for
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from . import http, weather
from .access import Identity, normalize
from .db import Closet, Outfit
from .events import Event, active_hours
from .http import FetchError
from .items import STATUSES, Item
from .recommend import Suggestion, SuggestionError, suggest
from .secrets_box import TOKEN_PREFIX, SecretError, SecretRedactingFilter
from .web_ai import ProviderCatalog, UserCredential, user_chain
from .web_calendars import Calendars, DayEvents, UserCalendars, fetch
from .web_store import UserContext, UserStorage, WebStorage, user_dir_name

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS web_outfits (
    outfit_id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    ref TEXT NOT NULL UNIQUE,
    origin TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    weather TEXT NOT NULL DEFAULT '',
    occasion TEXT NOT NULL DEFAULT '',
    events TEXT NOT NULL DEFAULT '[]',
    created TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS web_morning_runs (
    owner TEXT NOT NULL,
    day TEXT NOT NULL,
    created TEXT NOT NULL,
    token TEXT NOT NULL DEFAULT '',
    lease_until TEXT NOT NULL DEFAULT '',
    done INTEGER NOT NULL DEFAULT 0,
    closet TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (owner, day)
);
"""
# Columns added after the tables were first created; older morning claims count as done.
ADDED_COLUMNS = {
    "web_outfits": {
        "occasion": "TEXT NOT NULL DEFAULT ''",
        "events": "TEXT NOT NULL DEFAULT '[]'",
    },
    "web_morning_runs": {
        "token": "TEXT NOT NULL DEFAULT ''",
        "lease_until": "TEXT NOT NULL DEFAULT ''",
        "done": "INTEGER NOT NULL DEFAULT 1",
        "closet": "TEXT NOT NULL DEFAULT ''",
    },
}
# `web_morning_runs.done`: the pick is running (until `lease_until`), the day has an outfit,
# nothing suited (try again after `lease_until` or once the available items change), or the pick
# is waiting for the AI profile since `created` (any pass may try again).
RUNNING, DONE, NOTHING_SUITED, WAITING = 0, 1, 2, 3

ORIGINS = {
    "morning": "Morning pick",
    "pick": "Picked on request",
    "repick": "Re-picked",
    "with": "Picked from items with you",
    "manual": "Logged by you",
    "skip": "Skipped by you",
}
PICK_AHEAD = 15  # Open-Meteo forecasts reach 16 days out
LOG_BACK = 60  # how many days back worn items can be logged
HISTORY_PAGE = 50
MAX_OCCASION = 300
MAX_SUBSET = 40
MAX_REF_TEXT = 120
FEELS_SHIFT = {"runs_cold": -8.0, "runs_warm": 8.0}  # °F the offline rules shift feels-like by
MORNING_EVERY = 60.0  # seconds between scheduler passes
MORNING_LEASE = timedelta(minutes=15)  # a claim left by a stopped process expires after this
MORNING_RENEW = 60.0  # seconds between lease renewals while a morning pick runs
MORNING_RETRY = timedelta(hours=1)  # when nothing suited, try again after this (or a change)
MORNING_PROFILE_WAIT = timedelta(minutes=30)  # how long a pick waits for an unreachable AI profile
SHUTDOWN_GRACE = 10.0  # seconds the app waits for running morning picks when it stops
WEARABLE = tuple(s for s in STATUSES if s != "retired")
MORNING_WORKERS = 4  # morning picks run at once (each waits on weather and a provider)
_REF = re.compile(r"[0-9a-f]{16}")

NO_KEY_NOTE = (
    "No AI key is saved, so the offline rules picked this outfit. Add your own key under AI "
    "keys to have your model pick."
)
FAILED_NOTE = (
    "Your AI provider didn't give a usable answer, so the offline rules picked this outfit."
)
NO_PLACE_NOTE = "No location is saved in Settings, so this pick doesn't know the weather."
NO_WEATHER_NOTE = "The weather forecast was unavailable, so this pick doesn't account for it."
NO_CALENDAR_NOTE = "Your calendars couldn't be read, so this pick doesn't know your events."
DAY_HOURS = (7, 22)  # the hours a day's weather covers, stretched to fit its events
WORN_MESSAGE = (
    'This day\'s outfit is already logged as worn. Use "Log what I actually wore" to change it, '
    "or skip the day first."
)
CHANGED_MESSAGE = (
    "This day's outfit changed while the pick was being made (skipped, logged or picked "
    "elsewhere), so nothing was saved. Check the day, then pick again if you still want to."
)
ITEMS_CHANGED_MESSAGE = (
    "An item in this pick was moved to the laundry, put away, retired or deleted while the pick "
    "was being made, so nothing was saved. Pick again."
)


class OutfitError(ValueError):
    """A request that can't be done; `message` tells the user why (and what to do instead)."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.message = message
        self.status = status


class OutfitNotFoundError(LookupError):
    """No such outfit in this user's history."""


class ShuttingDownError(RuntimeError):
    """The app is stopping: a background pick starts no new provider or weather requests."""


@dataclass(frozen=True)
class OutfitEntry:
    """One saved outfit with what the web keeps about it."""

    outfit: Outfit
    ref: str
    origin: str = ""
    note: str = ""
    weather: str = ""
    created: str = ""
    occasion: str = ""
    events: tuple[str, ...] = ()

    @property
    def day(self) -> date:
        return date.fromisoformat(self.outfit.day)

    @property
    def status(self) -> str:
        return self.outfit.status

    @property
    def origin_label(self) -> str:
        if self.origin in ORIGINS:
            return ORIGINS[self.origin]
        return ORIGINS["manual"] if self.outfit.kind == "manual" else "Picked"

    @property
    def offline(self) -> bool:
        return self.outfit.source == "rules"


@dataclass(frozen=True)
class HistoryPage:
    """One page of history, newest first, with totals over the whole history."""

    entries: list[OutfitEntry]
    page: int
    pages: int
    totals: dict[str, int]


@dataclass
class Pick:
    """A suggestion with the weather and notes it was made with, and its saved entry if any."""

    suggestion: Suggestion
    day: date
    weather: str = ""
    place: str = ""
    notes: list[str] = field(default_factory=list)
    entry: OutfitEntry | None = None
    events: list[str] = field(default_factory=list)  # the day's events, as display lines


def event_line(event: Event, context: UserContext) -> str:
    """'9:30 am-10:45 am Design review @ Studio 201' in the user's clock (all-day events say
    so). Floating times (no timezone) are shown as written."""
    if event.all_day:
        when = "All day"
    else:
        start = event.start
        assert isinstance(start, datetime)
        when = context.format_time(start if start.tzinfo else start.time())
        end = event.end
        if isinstance(end, datetime):
            when += f"-{context.format_time(end if end.tzinfo else end.time())}"
    where = f" @ {event.location}" if event.location else ""
    return f"{when} {event.title}{where}"


def _event_lines(raw: object) -> tuple[str, ...]:
    try:
        lines = json.loads(str(raw or "[]"))
    except ValueError:
        return ()
    return tuple(str(x) for x in lines) if isinstance(lines, list) else ()


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _new_ref() -> str:
    return secrets.token_hex(8)


def _later(delta: timedelta) -> str:
    return (datetime.now(UTC) + delta).isoformat(timespec="seconds")


def _rollback_on_error(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.rollback()


Snapshot = tuple[tuple[int, str], ...]  # the day's (outfit id, status) rows when a pick began


def parse_day(text: str | None, today: date) -> date:
    """'', 'today', 'tomorrow' or YYYY-MM-DD -> a date, else OutfitError."""
    value = (text or "").strip().lower()
    if not value or value == "today":
        return today
    if value == "tomorrow":
        return today + timedelta(days=1)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise OutfitError("Dates look like 2026-11-24.") from None


def clean_occasion(text: object) -> str:
    occasion = " ".join(str(text or "").split())
    if len(occasion) > MAX_OCCASION:
        raise OutfitError(f"Keep the occasion to {MAX_OCCASION} characters or fewer.")
    return occasion


def _check_pick_day(day: date, today: date) -> None:
    if day < today:
        raise OutfitError("That day has passed, so it can't be picked for; log what you wore.")
    if day > today + timedelta(days=PICK_AHEAD):
        raise OutfitError(f"Outfits can be picked up to {PICK_AHEAD} days ahead.")


class UserOutfits:
    """One verified user's outfits (see the module docstring)."""

    def __init__(
        self,
        store: UserStorage,
        catalog: ProviderCatalog,
        *,
        weather_get: weather.Getter | None = None,
        llm_post: Callable[..., bytes] | None = None,
        redactor: SecretRedactingFilter | None = None,
        stopping: threading.Event | None = None,
        calendars: Calendars | None = None,
    ):
        """`stopping` (background picks only): once set, no new provider, weather or calendar
        request starts; the pick ends with ShuttingDownError instead. `calendars` reads the
        user's calendar sources for each pick (none: picks see a free day)."""
        self.store = store
        self.catalog = catalog
        self.stopping = stopping
        self.weather_get = self._guarded(weather_get or http.get_json)
        self.llm_post = self._guarded(llm_post or http.request) if stopping else llm_post
        self.redactor = redactor
        self.calendars: UserCalendars | None = (
            calendars.for_user(store, transport=self._guarded(calendars.transport or fetch))
            if calendars is not None
            else None
        )

    def _guarded(self, call: Callable) -> Callable:
        stopping = self.stopping
        if stopping is None:
            return call

        def guarded(*args: object, **kwargs: object):
            if stopping.is_set():
                raise ShuttingDownError("the app is stopping")
            return call(*args, **kwargs)

        return guarded

    @property
    def owner(self) -> str:
        return self.store.owner

    @contextmanager
    def _db(self) -> Iterator[Closet]:
        self.store.ensure_dirs()
        closet = Closet(self.store.db_path)
        try:
            closet.conn.executescript(SCHEMA)
            for table, columns in ADDED_COLUMNS.items():
                for column, spec in columns.items():
                    if self._has_column(closet.conn, table, column):
                        continue
                    try:
                        closet.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {spec}")
                    except sqlite3.OperationalError:
                        # Another request may have just added it.
                        if not self._has_column(closet.conn, table, column):
                            raise
            closet.conn.commit()
            yield closet
        finally:
            closet.close()

    @staticmethod
    def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
        return any(r["name"] == column for r in conn.execute(f"PRAGMA table_info({table})"))

    def context(self) -> UserContext:
        return self.store.context()

    # ---- items -------------------------------------------------------------------------------

    def items(self, statuses: tuple[str, ...] | None = ("available",)) -> list[Item]:
        if not self.store.db_path.is_file():
            return []
        with self._db() as closet:
            return closet.items(statuses)

    def items_by_id(self) -> dict[str, Item]:
        return {it.id: it for it in self.items(None)}

    def wearable(self) -> list[Item]:
        """Every item that isn't retired: what a subset pick or a worn log may name."""
        return [it for it in self.items(None) if it.status != "retired"]

    def resolve(self, ids: Sequence[str], names: str = "") -> list[Item]:
        """Items picked from a list (by ID) and/or typed as names or IDs, each matching exactly
        one item that isn't retired, in the order given and without repeats."""
        refs = [str(i).strip() for i in ids if str(i).strip()]
        refs += [part.strip() for part in re.split(r"[,;\n]", names or "") if part.strip()]
        if not refs:
            raise OutfitError("Choose at least one item, or type item names or IDs.")
        if len(refs) > MAX_SUBSET:
            raise OutfitError(f"Choose at most {MAX_SUBSET} items.")
        pool = self.wearable()
        by_id = {it.id: it for it in pool}
        chosen: dict[str, Item] = {}
        for ref in refs:
            if len(ref) > MAX_REF_TEXT:
                raise OutfitError("That item name is too long.")
            item = by_id.get(ref.upper())
            if item is None:
                needle = ref.lower()
                matches = [it for it in pool if needle in it.name.lower()]
                if not matches:
                    raise OutfitError(f"No item in your closet matches '{ref}'.")
                if len(matches) > 1:
                    options = ", ".join(f"{it.id} {it.name}" for it in matches[:6])
                    raise OutfitError(f"'{ref}' matches several items ({options}); use its ID.")
                item = matches[0]
            chosen.setdefault(item.id, item)
        return list(chosen.values())

    # ---- reading outfits -------------------------------------------------------------------------

    def _rows(
        self,
        closet: Closet,
        where: str,
        params: tuple,
        limit: int,
        offset: int = 0,
        *,
        commit: bool = True,
    ) -> list[OutfitEntry]:
        query = (
            "SELECT o.*, w.ref AS web_ref, w.origin AS web_origin, w.note AS web_note, "
            "w.weather AS web_weather, w.created AS web_created, w.occasion AS web_occasion, "
            "w.events AS web_events "
            "FROM outfits o "
            "LEFT JOIN web_outfits w ON w.outfit_id = o.id AND w.owner = ? "
            f"WHERE o.kind != 'trip' {where} ORDER BY o.day DESC, o.id DESC LIMIT ? OFFSET ?"
        )
        rows = closet.conn.execute(query, (self.owner, *params, limit, offset)).fetchall()
        missing = [row["id"] for row in rows if row["web_ref"] is None]
        if missing:  # an outfit written by something else (e.g. the CLI on this database)
            closet.conn.executemany(
                "INSERT OR IGNORE INTO web_outfits (outfit_id, owner, ref, created) "
                "VALUES (?, ?, ?, ?)",
                [(outfit_id, self.owner, _new_ref(), _utc_now()) for outfit_id in missing],
            )
            if commit:
                closet.conn.commit()
            rows = closet.conn.execute(query, (self.owner, *params, limit, offset)).fetchall()
        return [
            OutfitEntry(
                outfit=Closet._outfit(row),
                ref=row["web_ref"],
                origin=row["web_origin"] or "",
                note=self._open_note(row["web_note"] or "", row["web_ref"]),
                weather=row["web_weather"] or "",
                created=row["web_created"] or "",
                occasion=row["web_occasion"] or "",
                events=_event_lines(row["web_events"]),
            )
            for row in rows
        ]

    def history(self, limit: int = HISTORY_PAGE, offset: int = 0) -> list[OutfitEntry]:
        """Picks, worn outfits and skipped days, newest first."""
        if not self.store.db_path.is_file():
            return []
        with self._db() as closet:
            return self._rows(closet, "", (), limit, offset)

    def history_page(self, page: int = 1, per_page: int = HISTORY_PAGE) -> HistoryPage:
        """Page `page` (from 1, clamped to the last page) and totals over every outfit."""
        totals = dict.fromkeys(("planned", "worn", "skipped"), 0)
        if not self.store.db_path.is_file():
            return HistoryPage([], 1, 1, totals)
        with self._db() as closet:
            rows = closet.conn.execute(
                "SELECT status, COUNT(*) AS n FROM outfits WHERE kind != 'trip' GROUP BY status"
            ).fetchall()
            for row in rows:
                totals[row["status"]] = totals.get(row["status"], 0) + row["n"]
            pages = max(1, -(-sum(totals.values()) // per_page))
            page = min(max(1, page), pages)
            entries = self._rows(closet, "", (), per_page, (page - 1) * per_page)
        return HistoryPage(entries, page, pages, totals)

    def for_day(self, day: date) -> OutfitEntry | None:
        if not self.store.db_path.is_file():
            return None
        with self._db() as closet:
            rows = self._rows(closet, "AND o.day = ?", (day.isoformat(),), 1)
        return rows[0] if rows else None

    def entry(self, ref: str) -> OutfitEntry:
        if not _REF.fullmatch(ref or "") or not self.store.db_path.is_file():
            raise OutfitNotFoundError(ref)
        with self._db() as closet:
            rows = self._rows(closet, "AND w.ref = ?", (ref,), 1)
        if not rows:
            raise OutfitNotFoundError(ref)
        return rows[0]

    # ---- writing outfits -------------------------------------------------------------------------

    @staticmethod
    def _snapshot(closet: Closet, day: date) -> Snapshot:
        rows = closet.conn.execute(
            "SELECT id, status FROM outfits WHERE day = ? AND kind != 'trip' ORDER BY id",
            (day.isoformat(),),
        ).fetchall()
        return tuple((row["id"], row["status"]) for row in rows)

    def _note_aad(self, ref: str) -> str:
        return f"{self.owner}:outfit_note:{ref}"

    def _seal_note(self, note: str, ref: str) -> str:
        return self.store.crypto.encrypt(note, context=self._note_aad(ref)) if note else ""

    def _open_note(self, saved: str, ref: str) -> str:
        """An outfit's saved note; ones from before notes were encrypted are plain text."""
        if not saved.startswith(TOKEN_PREFIX):
            return saved
        try:
            return self.store.crypto.decrypt(saved, context=self._note_aad(ref))
        except SecretError:  # saved with a different APP_SECRET_KEY
            return ""

    def _insert(
        self,
        conn: sqlite3.Connection,
        outfit: Outfit,
        origin: str,
        *,
        note: str = "",
        weather_line: str = "",
        occasion: str = "",
        events: Sequence[str] = (),
    ) -> OutfitEntry:
        """Make `outfit` the day's outfit (replacing any other, as the CLI does) with a new
        ref. Runs inside the caller's transaction."""
        conn.execute("DELETE FROM outfits WHERE day = ? AND kind != 'trip'", (outfit.day,))
        cur = conn.execute(
            "INSERT INTO outfits (day, kind, items, bring, summary, why, tips, source, "
            "status, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                outfit.day,
                outfit.kind,
                json.dumps(outfit.items),
                json.dumps(outfit.bring),
                outfit.summary,
                outfit.why,
                json.dumps(outfit.tips),
                outfit.source,
                outfit.status,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        outfit.id = cur.lastrowid
        conn.execute("DELETE FROM web_outfits WHERE outfit_id NOT IN (SELECT id FROM outfits)")
        ref = _new_ref()
        created = _utc_now()
        conn.execute(
            "INSERT INTO web_outfits (outfit_id, owner, ref, origin, note, weather, occasion, "
            "events, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                outfit.id,
                self.owner,
                ref,
                origin,
                self._seal_note(note, ref),
                weather_line,
                occasion,
                json.dumps(list(events)),
                created,
            ),
        )
        return OutfitEntry(
            outfit, ref, origin, note, weather_line, created, occasion, tuple(events)
        )

    def _save(
        self,
        closet: Closet,
        outfit: Outfit,
        origin: str,
        *,
        note: str = "",
        weather_line: str = "",
        occasion: str = "",
        events: Sequence[str] = (),
        only_if_empty: bool = False,
        keep_worn: bool = True,
        expect: Snapshot | None = None,
        statuses: Collection[str] = (),
        claim: str = "",
    ) -> OutfitEntry | None:
        """Make `outfit` the day's outfit in one transaction that first checks:

        - `only_if_empty`: the day has no outfit (else nothing is written, None);
        - `keep_worn` (everything but a hand-logged worn outfit): the day isn't logged as worn;
        - `expect`: the day's outfit rows are still what they were when the pick began;
        - `statuses`: every item worn or brought still exists with one of these statuses;
        - `claim` (a morning claim's token): the claim is still held (else None); it is marked
          done with the save.

        A failed check other than `only_if_empty` or `claim` is OutfitError (409)."""
        conn = closet.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = self._snapshot(closet, date.fromisoformat(outfit.day))
            if only_if_empty and current:
                conn.rollback()
                return None
            if keep_worn and any(status == "worn" for _, status in current):
                raise OutfitError(WORN_MESSAGE, status=409)
            if expect is not None and current != expect:
                raise OutfitError(CHANGED_MESSAGE, status=409)
            if statuses:
                ids = list(dict.fromkeys([*outfit.items, *outfit.bring]))
                marks = ", ".join("?" * len(ids))
                found = dict(
                    conn.execute(
                        f"SELECT id, status FROM items WHERE id IN ({marks})", ids
                    ).fetchall()
                )
                if any(found.get(item_id) not in statuses for item_id in ids):
                    raise OutfitError(ITEMS_CHANGED_MESSAGE, status=409)
            if claim:
                done = conn.execute(
                    "UPDATE web_morning_runs SET done = ? WHERE owner = ? AND day = ? "
                    "AND token = ? AND done = ?",
                    (DONE, self.owner, outfit.day, claim, RUNNING),
                )
                if done.rowcount != 1:  # the lease ran out and another pass took the day
                    conn.rollback()
                    return None
            entry = self._insert(
                conn,
                outfit,
                origin,
                note=note,
                weather_line=weather_line,
                occasion=occasion,
                events=events,
            )
            conn.commit()
        except BaseException:
            _rollback_on_error(conn)
            raise
        return entry

    @staticmethod
    def _check_status(outfit: Outfit, status: str, today: date) -> None:
        if status == "worn":
            if not outfit.items:
                raise OutfitError("This day has no items to wear; log what you wore instead.")
            if date.fromisoformat(outfit.day) > today:
                raise OutfitError("That day hasn't happened yet, so it can't be logged as worn.")
        if status == "planned" and not outfit.items:
            raise OutfitError("Pick an outfit or log what you wore for this day instead.")

    def set_status(self, ref: str, status: str, now: datetime | None = None) -> OutfitEntry:
        """Confirm an outfit as worn, skip it (it won't count as worn), or put it back
        ("planned"), checked and written in one transaction. A hand-logged outfit was never a
        pick, so putting it back makes it worn again."""
        if status not in ("worn", "skipped", "planned"):
            raise OutfitError("Unknown outfit status.")
        if not _REF.fullmatch(ref or "") or not self.store.db_path.is_file():
            raise OutfitNotFoundError(ref)
        today = self._today(now)
        with self._db() as closet:
            conn = closet.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT o.* FROM outfits o JOIN web_outfits w ON w.outfit_id = o.id "
                    "AND w.owner = ? WHERE w.ref = ? AND o.kind != 'trip'",
                    (self.owner, ref),
                ).fetchone()
                if row is None:  # never this user's, or replaced by a newer pick
                    raise OutfitNotFoundError(ref)
                outfit = Closet._outfit(row)
                self._check_status(outfit, status, today)
                if status == "planned" and outfit.kind == "manual":
                    status = "worn"
                conn.execute("UPDATE outfits SET status = ? WHERE id = ?", (status, row["id"]))
                conn.commit()
            except BaseException:
                _rollback_on_error(conn)
                raise
        return self.entry(ref)

    def log_worn(
        self, day: date, ids: Sequence[str], names: str = "", now: datetime | None = None
    ) -> OutfitEntry:
        """Record what was actually worn on `day`, replacing that day's pick."""
        today = self._today(now)
        if day > today:
            raise OutfitError("That day hasn't happened yet; pick an outfit for it instead.")
        if day < today - timedelta(days=LOG_BACK):
            raise OutfitError(f"Worn outfits can be logged up to {LOG_BACK} days back.")
        chosen = self.resolve(ids, names)
        with self._db() as closet:
            entry = self._save(
                closet,
                Outfit(
                    day=day.isoformat(),
                    kind="manual",
                    items=[it.id for it in chosen],
                    summary="Logged by you",
                    status="worn",
                ),
                "manual",
                keep_worn=False,
            )
        assert entry is not None
        return entry

    def skip_day(self, day: date, now: datetime | None = None) -> OutfitEntry:
        """Skip `day` so it won't count as worn: its outfit if it has one, else an empty
        record of the skip. The lookup and the write are one transaction, so a re-pick in
        another tab can't make a valid skip miss."""
        today = self._today(now)
        if day > today + timedelta(days=PICK_AHEAD):
            raise OutfitError(f"Days can be skipped up to {PICK_AHEAD} days ahead.")
        if day < today - timedelta(days=LOG_BACK):
            raise OutfitError(f"Days can be skipped up to {LOG_BACK} days back.")
        with self._db() as closet:
            conn = closet.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT id FROM outfits WHERE day = ? AND kind != 'trip' "
                    "ORDER BY id DESC LIMIT 1",
                    (day.isoformat(),),
                ).fetchone()
                if row is not None:
                    conn.execute(
                        "UPDATE outfits SET status = 'skipped' WHERE day = ? AND kind != 'trip'",
                        (day.isoformat(),),
                    )
                    outfit_id = row["id"]
                else:
                    skipped = Outfit(
                        day=day.isoformat(),
                        kind="manual",
                        items=[],
                        summary="Skipped day",
                        status="skipped",
                    )
                    outfit_id = self._insert(conn, skipped, "skip").outfit.id
                rows = self._rows(closet, "AND o.id = ?", (outfit_id,), 1, commit=False)
                conn.commit()
            except BaseException:
                _rollback_on_error(conn)
                raise
        if not rows:
            raise OutfitError(CHANGED_MESSAGE, status=409)
        return rows[0]

    # ---- picking ---------------------------------------------------------------------------------

    def _today(self, now: datetime | None) -> date:
        context = self.context()
        return context.local(now).date() if now else context.today()

    def _credentials(self) -> list[UserCredential]:
        try:
            return self.store.credentials()
        except Exception as e:  # a key saved under another APP_SECRET_KEY can't be read
            log.warning("Saved AI keys could not be decrypted (%s); using offline rules", e)
            return []

    def _no_key_note(self) -> str:
        note = self.store.profile_note(
            "the offline rules picked this outfit", "to have your model pick"
        )
        return note or NO_KEY_NOTE

    def _place(self, context: UserContext) -> weather.Place:
        key = weather.place_key(context.location, context.country, country_only=True)
        with self._db() as closet:
            cached = closet.cache_get(key)
        if cached:
            return weather.Place(**cached)
        place = context.place(self.weather_get)
        with self._db() as closet:
            closet.cache_set(key, place.__dict__)
        return place

    def _events(self, context: UserContext, day: date) -> DayEvents:
        """The day's events from the user's calendars; a failure costs only the events."""
        if self.calendars is None:
            return DayEvents()
        try:
            return self.calendars.day_events(day, context.tz)
        except ShuttingDownError:
            raise
        except Exception as e:  # one broken calendar must never stop a pick
            log.warning("Calendars unavailable for a pick: %s", type(e).__name__)
            return DayEvents(notes=[NO_CALENDAR_NOTE])

    def _weather(
        self, context: UserContext, day: date, hours: tuple[int, int] = DAY_HOURS
    ) -> tuple[weather.DayWeather | None, str, str]:
        """(the day's weather, the place name, a note when there's no weather)."""
        if not context.location:
            return None, "", NO_PLACE_NOTE
        try:
            place = self._place(context)
            raw = weather.fetch_day(place, day, self.weather_get)
            return context.day_weather(raw, day, *hours), place.name, ""
        except (weather.WeatherError, FetchError, KeyError, IndexError, TypeError, ValueError) as e:
            log.info("Weather unavailable for a pick: %s", type(e).__name__)
            return None, "", NO_WEATHER_NOTE

    def _suggest(
        self,
        context: UserContext,
        day: date,
        items: list[Item],
        history: list[Outfit],
        *,
        occasion: str = "",
        restricted: bool = False,
        avoid: Sequence[str] = (),
    ) -> Pick:
        calendar = self._events(context, day)
        hours = active_hours(calendar.events, DAY_HOURS)
        wx, place, weather_note = self._weather(context, day, hours)
        prefs = context.preferences
        ctx = context.outfit_context(
            day,
            weather=wx,
            events=calendar.events,
            occasion=occasion,
            feels_shift=FEELS_SHIFT.get(prefs.warmth, 0.0),
            colors=tuple(c for c in prefs.colors.split(",") if c.strip()),
        )
        if place:
            ctx.place = place
        keys = self._credentials()
        chain, skipped = user_chain(
            keys, self.catalog, post=self.llm_post, email=self.store.shared_ai_email
        )
        guard: AbstractContextManager = (
            self.redactor.protect(*(k.api_key for k in keys)) if self.redactor else nullcontext()
        )
        with guard:
            sug = suggest(
                ctx, items, history, chain, restricted=restricted, avoid=list(avoid), vary=True
            )
        notes = []
        if sug.source == "rules":
            if chain is None:
                notes.append(self._no_key_note())
            else:
                notes += [FAILED_NOTE, *self.store.outage_notes()]
            notes += [
                f"{w[0].upper()}{w[1:]}." for w in sug.warnings if w.startswith("the offline rules")
            ]
        if skipped:
            notes.append(
                f"Skipped saved providers that can't pick outfits here: {', '.join(skipped)}."
            )
        if weather_note:
            notes.append(weather_note)
        notes += calendar.notes
        lines = [event_line(e, context) for e in calendar.events]
        return Pick(sug, day, wx.line() if wx else "", place, notes, events=lines)

    def _outfit_from(self, pick: Pick, kind: str = "daily") -> Outfit:
        sug = pick.suggestion
        return Outfit(
            day=pick.day.isoformat(),
            kind=kind,
            items=sug.items,
            bring=sug.bring,
            summary=sug.summary,
            why=sug.why,
            tips=sug.tips,
            source=sug.source,
        )

    def pick(
        self,
        day: date | None = None,
        *,
        origin: str = "pick",
        occasion: str | None = None,
        repick: bool = False,
        now: datetime | None = None,
        only_if_empty: bool = False,
        claim: str = "",
    ) -> Pick:
        """Pick and save the day's outfit from the available items. A re-pick steers away from
        the outfit it replaces and keeps its occasion unless `occasion` is given; a day logged
        as worn is not re-picked. The save is a conflict (409) if the day's outfit or the
        chosen items changed while the pick was being made."""
        context = self.context()
        today = context.local(now).date() if now else context.today()
        day = day or today
        _check_pick_day(day, today)
        items = self.items()
        if not items:
            raise OutfitError(
                "Nothing in your closet is available to wear. Add items, or move some out of "
                "the laundry."
            )
        with self._db() as closet:
            history = closet.history(day)
            rows = self._rows(closet, "AND o.day = ?", (day.isoformat(),), 1)
            snapshot = self._snapshot(closet, day)
        current = rows[0] if rows else None
        if current is not None and current.status == "worn" and not only_if_empty:
            raise OutfitError(WORN_MESSAGE, status=409)  # checked again when saving
        if occasion is None:
            occasion = current.occasion if repick and current is not None else ""
        occasion = clean_occasion(occasion)
        avoid = current.outfit.items if repick and current is not None else []
        pick = self._suggest(context, day, items, history, occasion=occasion, avoid=avoid)
        if not pick.suggestion.items:
            raise OutfitError("Nothing in your closet suits this day; check your closet.")
        with self._db() as closet:
            pick.entry = self._save(
                closet,
                self._outfit_from(pick),
                origin,
                note=" ".join(pick.notes),
                weather_line=pick.weather,
                occasion=occasion,
                events=pick.events,
                only_if_empty=only_if_empty,
                expect=snapshot,
                statuses=("available",),
                claim=claim,
            )
        return pick

    def pick_with(
        self,
        day: date,
        ids: Sequence[str],
        names: str = "",
        occasion: str = "",
        *,
        wear: bool = False,
        now: datetime | None = None,
    ) -> Pick:
        """The best outfit from only the named or selected items; saved as the day's outfit
        only when `wear` is set (like `outfit with --wear`), and then only if the day's outfit
        and the chosen items didn't change meanwhile."""
        today = self._today(now)
        _check_pick_day(day, today)
        occasion = clean_occasion(occasion)
        chosen = self.resolve(ids, names)
        with self._db() as closet:
            history = closet.history(day)
            current = closet.outfit_for(day)
            snapshot = self._snapshot(closet, day)
        if wear and current is not None and current.status == "worn":
            raise OutfitError(WORN_MESSAGE, status=409)  # checked again when saving
        pick = self._suggest(
            self.context(), day, chosen, history, occasion=occasion, restricted=True
        )
        if wear:
            if not pick.suggestion.items:
                raise OutfitError("None of those items is needed that day, so nothing was saved.")
            with self._db() as closet:
                pick.entry = self._save(
                    closet,
                    self._outfit_from(pick, kind="with"),
                    "with",
                    note=" ".join(pick.notes),
                    weather_line=pick.weather,
                    occasion=occasion,
                    events=pick.events,
                    expect=snapshot,
                    statuses=WEARABLE,
                )
        return pick

    # ---- the morning pick ------------------------------------------------------------------------

    def morning_day(self, now: datetime | None = None) -> date | None:
        """The local day a morning pick is due for, or None: the user must have saved their
        settings (timezone and morning time) and it must be at or after that time locally."""
        context = self.context()
        if not context.preferences.updated:
            return None
        local = context.local(now) if now else context.now()
        if local.time().replace(tzinfo=None) < context.morning.replace(tzinfo=None):
            return None
        return local.date()

    @staticmethod
    def _closet_mark(conn: sqlite3.Connection) -> str:
        """A fingerprint of the available items: a claim where nothing suited is retried as
        soon as it changes."""
        rows = conn.execute("SELECT * FROM items WHERE status = 'available' ORDER BY id")
        text = json.dumps([list(row) for row in rows], default=str)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _blocked(self, conn: sqlite3.Connection, day: date) -> bool:
        """Whether the day's morning claim stops a new pick: done, still running within its
        lease, or nothing suited and neither the cooldown nor the closet has changed since."""
        row = conn.execute(
            "SELECT lease_until, done, closet FROM web_morning_runs WHERE owner = ? AND day = ?",
            (self.owner, day.isoformat()),
        ).fetchone()
        if row is None:
            return False
        if row["done"] == DONE:
            return True
        if row["lease_until"] <= _utc_now():
            return False
        return row["done"] == RUNNING or row["closet"] == self._closet_mark(conn)

    def morning_due(self, now: datetime | None = None) -> date | None:
        """The local day a morning pick should be made for now, or None: it must be due
        (`morning_day`), the day must have no outfit, there must be something to wear, and no
        claim for the day may block it (`_blocked`). Reads only; no network calls."""
        if not self.store.db_path.is_file():
            return None
        day = self.morning_day(now)
        if day is None:
            return None
        with self._db() as closet:
            if closet.outfit_for(day) is not None or not closet.items():
                return None
            if self._blocked(closet.conn, day):
                return None
        return day

    def waiting_for_profile(self, day: date) -> bool:
        """Whether the day's morning pick is being held back until the AI profile answers."""
        if self.store.profile is None or not self.store.db_path.is_file():
            return False
        with self._db() as closet:
            row = closet.conn.execute(
                "SELECT 1 FROM web_morning_runs WHERE owner = ? AND day = ? AND done = ?",
                (self.owner, day.isoformat(), WAITING),
            ).fetchone()
        return row is not None

    def _claim_morning(self, day: date) -> str:
        """Take the day's morning claim; its token, or '' if the day has an outfit or another
        claim blocks it."""
        token = secrets.token_hex(8)
        with self._db() as closet:
            conn = closet.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                has_outfit = conn.execute(
                    "SELECT 1 FROM outfits WHERE day = ? AND kind != 'trip'", (day.isoformat(),)
                ).fetchone()
                if has_outfit or self._blocked(conn, day):
                    conn.rollback()
                    return ""
                waiting = conn.execute(
                    "SELECT created FROM web_morning_runs WHERE owner = ? AND day = ? AND done = ?",
                    (self.owner, day.isoformat(), WAITING),
                ).fetchone()
                conn.execute(
                    "INSERT OR REPLACE INTO web_morning_runs "
                    "(owner, day, created, token, lease_until, done, closet) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        self.owner,
                        day.isoformat(),
                        waiting["created"] if waiting else _utc_now(),  # when the wait began
                        token,
                        _later(MORNING_LEASE),
                        RUNNING,
                        self._closet_mark(conn),  # before the pick reads the closet
                    ),
                )
                conn.commit()
            except BaseException:
                _rollback_on_error(conn)
                raise
        return token

    def _renew_claim(self, day: date, token: str) -> bool:
        """Push a running claim's lease out again; False once the claim is no longer held."""
        with self._db() as closet:
            cur = closet.conn.execute(
                "UPDATE web_morning_runs SET lease_until = ? WHERE owner = ? AND day = ? "
                "AND token = ? AND done = ?",
                (_later(MORNING_LEASE), self.owner, day.isoformat(), token, RUNNING),
            )
            closet.conn.commit()
            return cur.rowcount == 1

    @contextmanager
    def _keeping_claim(self, day: date, token: str) -> Iterator[None]:
        """Renew the claim's lease every `MORNING_RENEW` seconds while the pick runs, so a slow
        provider never lets the lease lapse and another worker start the same pick."""
        finished = threading.Event()

        def renew() -> None:
            while not finished.wait(MORNING_RENEW):
                try:
                    if not self._renew_claim(day, token):
                        return
                except Exception as e:  # the pick itself reports real database trouble
                    log.warning("Morning claim renewal failed: %s", type(e).__name__)

        thread = threading.Thread(target=renew, name="morning-claim", daemon=True)
        thread.start()
        try:
            yield
        finally:
            finished.set()

    def _end_claim(self, day: date, token: str, *, outcome: str) -> None:
        """'done' (the day has an outfit), 'nothing' (nothing suited: retry after
        `MORNING_RETRY` or once the closet differs from when the claim was taken), 'wait' (for
        the AI profile; the next pass tries) or 'retry' (let it go; the next pass tries)."""
        with self._db() as closet:
            conn = closet.conn
            key = (self.owner, day.isoformat(), token, RUNNING)
            if outcome == "done":
                conn.execute(
                    "UPDATE web_morning_runs SET done = ? "
                    "WHERE owner = ? AND day = ? AND token = ? AND done = ?",
                    (DONE, *key),
                )
            elif outcome == "nothing":
                conn.execute(
                    "UPDATE web_morning_runs SET done = ?, lease_until = ? "
                    "WHERE owner = ? AND day = ? AND token = ? AND done = ?",
                    (NOTHING_SUITED, _later(MORNING_RETRY), *key),
                )
            elif outcome == "wait":
                conn.execute(
                    "UPDATE web_morning_runs SET done = ?, lease_until = '' "
                    "WHERE owner = ? AND day = ? AND token = ? AND done = ?",
                    (WAITING, *key),
                )
            else:
                conn.execute(
                    "DELETE FROM web_morning_runs "
                    "WHERE owner = ? AND day = ? AND token = ? AND done = ?",
                    key,
                )
            conn.commit()

    def _waits_for_profile(self, day: date, token: str) -> bool:
        """Whether a claimed morning should wait: its user has no usable key only because their
        AI profile can't be reached, and that hasn't lasted `MORNING_PROFILE_WAIT` yet."""
        if self.store.profile is None:
            return False
        chain, _ = user_chain(self._credentials(), self.catalog, post=self.llm_post)
        if chain is not None or not self.store.profile_down:
            return False
        with self._db() as closet:
            row = closet.conn.execute(
                "SELECT created FROM web_morning_runs WHERE owner = ? AND day = ? AND token = ?",
                (self.owner, day.isoformat(), token),
            ).fetchone()
        return row is not None and row["created"] > _later(-MORNING_PROFILE_WAIT)

    def ensure_morning(self, now: datetime | None = None) -> OutfitEntry | None:
        """Make today's morning pick if it is due and the day has no outfit yet. Returns the
        new entry, or None when nothing was due, the day already had an outfit, nothing in the
        closet suited it, the AI profile is worth waiting for, or another request or the
        scheduler claimed the day first."""
        day = self.morning_due(now)
        if day is None:
            return None
        token = self._claim_morning(day)
        if not token:
            return None
        try:
            if self._waits_for_profile(day, token):
                self._end_claim(day, token, outcome="wait")
                return None
            with self._keeping_claim(day, token):
                pick = self.pick(day, origin="morning", now=now, only_if_empty=True, claim=token)
        except OutfitError as e:
            # 409: an item changed mid-pick, so try again next pass; else nothing suits for now.
            self._end_claim(day, token, outcome="retry" if e.status == 409 else "nothing")
            return None
        except SuggestionError:
            self._end_claim(day, token, outcome="nothing")
            return None
        except BaseException:
            self._end_claim(day, token, outcome="retry")  # e.g. a crash or shutdown
            raise
        if pick.entry is None:  # the day got an outfit meanwhile, or the claim was lost
            self._end_claim(day, token, outcome="done")
        return pick.entry


class Outfits:
    """Builds each user's `UserOutfits` with the app's catalog, weather getter, model transport
    and log redactor, and runs the morning picks for every user who saved their settings."""

    def __init__(
        self,
        storage: WebStorage,
        catalog: ProviderCatalog,
        *,
        weather_get: weather.Getter | None = None,
        llm_post: Callable[..., bytes] | None = None,
        redactor: SecretRedactingFilter | None = None,
        allowed_emails: Collection[str] | None = None,
        workers: int = MORNING_WORKERS,
        calendars: Calendars | None = None,
    ):
        """`allowed_emails` is who the scheduler may pick for: the Access allowlist, or just
        the development identity. None (tests, tools) means every user with saved settings."""
        self.storage = storage
        self.catalog = catalog
        self.weather_get = weather_get
        self.llm_post = llm_post
        self.redactor = redactor
        self.calendars = calendars
        self.allowed = (
            None if allowed_emails is None else frozenset(normalize(e) for e in allowed_emails)
        )
        self.workers = max(1, workers)
        self._closing = threading.Event()
        self._queue: queue.SimpleQueue[tuple[Identity, datetime, Future[bool]] | None] = (
            queue.SimpleQueue()
        )
        self._threads: list[threading.Thread] = []
        self._running: dict[str, Future[bool]] = {}
        self._lock = threading.Lock()

    def for_user(self, identity: Identity, *, background: bool = False) -> UserOutfits:
        """The user's outfits. A `background` (scheduler) instance stops making provider and
        weather requests once the app starts shutting down."""
        return UserOutfits(
            self.storage.for_user(identity),
            self.catalog,
            weather_get=self.weather_get,
            llm_post=self.llm_post,
            redactor=self.redactor,
            stopping=self._closing if background else None,
            calendars=self.calendars,
        )

    def users(self) -> list[Identity]:
        """Every user who has saved settings, found from their own folders."""
        root = self.storage.base_dir / "users"
        if not root.is_dir():
            return []
        found: list[Identity] = []
        for db_path in sorted(root.glob("*/closet.db")):
            try:
                conn = sqlite3.connect(db_path)
                try:
                    rows = conn.execute(
                        "SELECT owner FROM user_preferences WHERE updated != ''"
                    ).fetchall()
                finally:
                    conn.close()
            except sqlite3.Error:
                continue  # no settings saved yet
            for (owner,) in rows:
                if not isinstance(owner, str) or not owner.startswith("user:"):
                    continue
                identity = Identity(kind="user", email=owner.removeprefix("user:"))
                if self.allowed is not None and normalize(identity.email) not in self.allowed:
                    continue  # removed from the allowlist: their saved key is never used
                if user_dir_name(identity) == db_path.parent.name:  # never someone else's folder
                    found.append(identity)
        return found

    def due(self, now: datetime | None = None) -> list[Identity]:
        """Users whose morning pick should be made now. Reads only; no network calls."""
        found = []
        for identity in self.users():
            try:
                if self.for_user(identity).morning_due(now) is not None:
                    found.append(identity)
            except Exception as e:  # one user's broken folder must not stop the others
                log.warning("Morning check failed for one user: %s", type(e).__name__)
        return found

    def _morning_job(self, identity: Identity, now: datetime | None) -> bool:
        try:
            if self._closing.is_set():
                return False
            return self.for_user(identity, background=True).ensure_morning(now) is not None
        except ShuttingDownError:
            return False  # the claim was let go; the next start picks again
        except Exception as e:  # one user's failure must not stop the others
            log.warning("Morning pick failed for one user: %s", type(e).__name__)
            return False

    def _work(self) -> None:
        while (job := self._queue.get()) is not None:
            identity, now, future = job
            try:
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(self._morning_job(identity, now))
                    except BaseException as e:
                        future.set_exception(e)
            finally:
                with self._lock:
                    if self._running.get(identity.email) is future:
                        del self._running[identity.email]

    def start(self) -> None:
        """Accept morning jobs again (the app calls this when it starts)."""
        self._closing.clear()

    def start_morning(self, now: datetime | None = None) -> list[Future[bool]]:
        """Check who is due, then hand their picks to the worker threads (at most `workers`
        at once). A user whose pick is still running isn't queued again, and nothing is queued
        once the app is closing. Returns the new jobs."""
        if self._closing.is_set():
            return []
        now = now or datetime.now(UTC)  # every job picks for the local day it was due on
        jobs: list[Future[bool]] = []
        for identity in self.due(now):
            with self._lock:
                if self._closing.is_set():
                    break
                if identity.email in self._running:
                    continue
                future: Future[bool] = Future()
                self._running[identity.email] = future
                self._threads = [t for t in self._threads if t.is_alive()]
                if len(self._threads) < self.workers:
                    # Daemon threads: a provider request still running at exit can't hold it up.
                    thread = threading.Thread(target=self._work, name="morning-pick", daemon=True)
                    thread.start()
                    self._threads.append(thread)
                self._queue.put((identity, now, future))
            jobs.append(future)
        return jobs

    def close(self, timeout: float = SHUTDOWN_GRACE) -> bool:
        """Stop queuing morning picks, cancel queued ones, stop running ones from starting new
        provider or weather requests, and wait up to `timeout` seconds for them to finish.
        True if they all finished in time."""
        self._closing.set()
        with self._lock:
            active = list(self._running.values())
            for future in active:
                future.cancel()  # only queued jobs cancel; running ones keep going
            for _ in self._threads:
                self._queue.put(None)
            self._threads = []
        _, pending = wait_for(active, timeout=max(0.0, timeout))
        if pending:
            log.warning("%d morning pick(s) still running at shutdown", len(pending))
        return not pending

    def run_morning(self, now: datetime | None = None) -> int:
        """One scheduler pass that waits for its picks. Returns how many were made."""
        made = sum(job.result() for job in self.start_morning(now))
        if made:
            log.info("Made %d morning outfit pick(s)", made)
        return made

    def loop(self, stop: threading.Event, every: float = MORNING_EVERY) -> None:
        """Check for due morning picks now and every `every` seconds until `stop` is set,
        without waiting for slow picks before the next check. Stopping queues nothing more;
        `close` waits for the picks still running."""
        try:
            while True:
                try:
                    self.start_morning()
                except Exception as e:
                    log.warning("Morning check failed: %s", type(e).__name__)
                if stop.wait(every):
                    break
        finally:
            self._closing.set()

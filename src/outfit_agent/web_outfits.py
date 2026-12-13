"""Daily outfits in `outfit web`: on-demand picks, re-picks, picks from a subset of items, the
morning auto-pick, worn and skip logging, and history, all per user.

Outfits live in the user's own `closet.db`, in the CLI's `outfits` table (`db.Outfit`), so the
variety rules read the same history the CLI writes. `web_outfits` adds what the web needs:

- a random `ref` (16 hex characters) per outfit for its URL, so another user's outfit is simply
  not found (404), even though both databases number outfits 1, 2, 3, ...;
- how the outfit was made (morning, on demand, re-pick, from items with you, logged by hand);
- the note shown when the offline rules picked it, and the weather line it was picked for.

`web_morning_runs` records each local day a morning pick ran for. The scheduler and page views
both call `ensure_morning`; whichever claims the day first picks, so a day never gets two morning
picks, and a day that already has an outfit gets none. A claim is a lease with an owner token: it
is marked done in the same transaction that saves the outfit, and a claim left behind by a
process that stopped mid-pick expires after `MORNING_LEASE`, so the next pass can try again.

The scheduler (`Outfits.loop`) only picks for accounts the app still lets in (the Access email
allowlist, or the development identity). Each pass checks who is due without any network calls,
then runs those picks on a small thread pool, so one slow forecast or provider doesn't hold up
everyone else's morning.

A day logged as worn is never replaced by a pick; only "Log what I actually wore" changes it.

Every model answer goes through `recommend.suggest`, which checks it with `check_answer` against
the items offered and falls back to the offline rules. Only the requesting user's own decrypted
keys are used (`web_ai.user_chain`), and they are redacted from logs while in use.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Collection, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from . import http, weather
from .access import Identity, normalize
from .db import Closet, Outfit
from .http import FetchError
from .items import Item
from .recommend import Suggestion, SuggestionError, suggest
from .secrets_box import SecretRedactingFilter
from .web_ai import ProviderCatalog, UserCredential, user_chain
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
    created TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS web_morning_runs (
    owner TEXT NOT NULL,
    day TEXT NOT NULL,
    created TEXT NOT NULL,
    token TEXT NOT NULL DEFAULT '',
    lease_until TEXT NOT NULL DEFAULT '',
    done INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, day)
);
"""
# Columns added to `web_morning_runs` after it was first created; older rows count as done.
CLAIM_COLUMNS = {
    "token": "TEXT NOT NULL DEFAULT ''",
    "lease_until": "TEXT NOT NULL DEFAULT ''",
    "done": "INTEGER NOT NULL DEFAULT 1",
}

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
WORN_MESSAGE = (
    'This day\'s outfit is already logged as worn. Use "Log what I actually wore" to change it, '
    "or skip the day first."
)


class OutfitError(ValueError):
    """A request that can't be done; `message` tells the user why (and what to do instead)."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.message = message
        self.status = status


class OutfitNotFoundError(LookupError):
    """No such outfit in this user's history."""


@dataclass(frozen=True)
class OutfitEntry:
    """One saved outfit with what the web keeps about it."""

    outfit: Outfit
    ref: str
    origin: str = ""
    note: str = ""
    weather: str = ""
    created: str = ""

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


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _new_ref() -> str:
    return secrets.token_hex(8)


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
            have = {r["name"] for r in closet.conn.execute("PRAGMA table_info(web_morning_runs)")}
            for column, spec in CLAIM_COLUMNS.items():
                if column not in have:
                    closet.conn.execute(f"ALTER TABLE web_morning_runs ADD COLUMN {column} {spec}")
            closet.conn.commit()
            yield closet
        finally:
            closet.close()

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
        self, closet: Closet, where: str, params: tuple, limit: int, offset: int = 0
    ) -> list[OutfitEntry]:
        query = (
            "SELECT o.*, w.ref AS web_ref, w.origin AS web_origin, w.note AS web_note, "
            "w.weather AS web_weather, w.created AS web_created FROM outfits o "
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
            closet.conn.commit()
            rows = closet.conn.execute(query, (self.owner, *params, limit, offset)).fetchall()
        return [
            OutfitEntry(
                outfit=Closet._outfit(row),
                ref=row["web_ref"],
                origin=row["web_origin"] or "",
                note=row["web_note"] or "",
                weather=row["web_weather"] or "",
                created=row["web_created"] or "",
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

    def _save(
        self,
        closet: Closet,
        outfit: Outfit,
        origin: str,
        *,
        note: str = "",
        weather_line: str = "",
        only_if_empty: bool = False,
        keep_worn: bool = True,
        claim: str = "",
    ) -> OutfitEntry | None:
        """Make `outfit` the day's outfit (replacing any other, as the CLI does) with its ref, in
        one transaction. With `only_if_empty` nothing is written if the day already has one.
        With `keep_worn` (everything but a hand-logged worn outfit) a day logged as worn is
        never replaced: OutfitError (409). With `claim` (a morning claim's token) nothing is
        written unless that claim is still held, and the claim is marked done with the save."""
        conn = closet.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = conn.execute(
                "SELECT status FROM outfits WHERE day = ? AND kind != 'trip'", (outfit.day,)
            ).fetchall()
            if only_if_empty and current:
                conn.rollback()
                return None
            if keep_worn and any(row["status"] == "worn" for row in current):
                conn.rollback()
                raise OutfitError(WORN_MESSAGE, status=409)
            if claim:
                done = conn.execute(
                    "UPDATE web_morning_runs SET done = 1 WHERE owner = ? AND day = ? "
                    "AND token = ? AND done = 0",
                    (self.owner, outfit.day, claim),
                )
                if done.rowcount != 1:  # the lease ran out and another pass took the day
                    conn.rollback()
                    return None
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
            conn.execute(
                "DELETE FROM web_outfits WHERE outfit_id NOT IN (SELECT id FROM outfits)",
            )
            ref = _new_ref()
            created = _utc_now()
            conn.execute(
                "INSERT INTO web_outfits (outfit_id, owner, ref, origin, note, weather, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (outfit.id, self.owner, ref, origin, note, weather_line, created),
            )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        return OutfitEntry(outfit, ref, origin, note, weather_line, created)

    def set_status(self, ref: str, status: str, now: datetime | None = None) -> OutfitEntry:
        """Confirm an outfit as worn, skip it (it won't count as worn), or put it back."""
        if status not in ("worn", "skipped", "planned"):
            raise OutfitError("Unknown outfit status.")
        entry = self.entry(ref)
        if status == "worn":
            if not entry.outfit.items:
                raise OutfitError("This day has no items to wear; log what you wore instead.")
            if entry.day > self._today(now):
                raise OutfitError("That day hasn't happened yet, so it can't be logged as worn.")
        if status == "planned" and not entry.outfit.items:
            raise OutfitError("Pick an outfit or log what you wore for this day instead.")
        with self._db() as closet:
            closet.conn.execute(
                "UPDATE outfits SET status = ? WHERE id = ?", (status, entry.outfit.id)
            )
            closet.conn.commit()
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
        record of the skip."""
        today = self._today(now)
        if day > today + timedelta(days=PICK_AHEAD):
            raise OutfitError(f"Days can be skipped up to {PICK_AHEAD} days ahead.")
        if day < today - timedelta(days=LOG_BACK):
            raise OutfitError(f"Days can be skipped up to {LOG_BACK} days back.")
        with self._db() as closet:
            entry = self._save(
                closet,
                Outfit(
                    day=day.isoformat(),
                    kind="manual",
                    items=[],
                    summary="Skipped day",
                    status="skipped",
                ),
                "skip",
                only_if_empty=True,
            )
        if entry is not None:
            return entry
        current = self.for_day(day)  # the day has an outfit: skip that one
        assert current is not None
        return self.set_status(current.ref, "skipped", now)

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

    def _place(self, context: UserContext) -> weather.Place:
        key = f"geo:{context.country}:{context.location.lower()}"
        with self._db() as closet:
            cached = closet.cache_get(key)
        if cached:
            return weather.Place(**cached)
        place = context.place(self.weather_get)
        with self._db() as closet:
            closet.cache_set(key, place.__dict__)
        return place

    def _weather(
        self, context: UserContext, day: date
    ) -> tuple[weather.DayWeather | None, str, str]:
        """(the day's weather, the place name, a note when there's no weather)."""
        if not context.location:
            return None, "", NO_PLACE_NOTE
        try:
            place = self._place(context)
            raw = weather.fetch_day(place, day, self.weather_get)
            return context.day_weather(raw, day), place.name, ""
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
        wx, place, weather_note = self._weather(context, day)
        prefs = context.preferences
        ctx = context.outfit_context(
            day,
            weather=wx,
            occasion=occasion,
            feels_shift=FEELS_SHIFT.get(prefs.warmth, 0.0),
            colors=tuple(c for c in prefs.colors.split(",") if c.strip()),
        )
        if place:
            ctx.place = place
        keys = self._credentials()
        chain, skipped = user_chain(keys, self.catalog, post=self.llm_post)
        guard: AbstractContextManager = (
            self.redactor.protect(*(k.api_key for k in keys)) if self.redactor else nullcontext()
        )
        with guard:
            sug = suggest(ctx, items, history, chain, restricted=restricted, avoid=list(avoid))
        notes = []
        if sug.source == "rules":
            notes.append(NO_KEY_NOTE if chain is None else FAILED_NOTE)
            notes += [
                f"{w[0].upper()}{w[1:]}." for w in sug.warnings if w.startswith("the offline rules")
            ]
        if skipped:
            notes.append(
                f"Skipped saved providers that can't pick outfits here: {', '.join(skipped)}."
            )
        if weather_note:
            notes.append(weather_note)
        return Pick(sug, day, wx.line() if wx else "", place, notes)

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
        occasion: str = "",
        repick: bool = False,
        now: datetime | None = None,
        only_if_empty: bool = False,
        claim: str = "",
    ) -> Pick:
        """Pick and save the day's outfit from the available items. A re-pick steers away from
        the outfit it replaces; a day logged as worn is not re-picked."""
        context = self.context()
        today = context.local(now).date() if now else context.today()
        day = day or today
        _check_pick_day(day, today)
        occasion = clean_occasion(occasion)
        items = self.items()
        if not items:
            raise OutfitError(
                "Nothing in your closet is available to wear. Add items, or move some out of "
                "the laundry."
            )
        with self._db() as closet:
            history = closet.history(day)
            current = closet.outfit_for(day)
        if current is not None and current.status == "worn" and not only_if_empty:
            raise OutfitError(WORN_MESSAGE, status=409)  # checked again when saving
        avoid = current.items if repick and current is not None else []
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
                only_if_empty=only_if_empty,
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
        only when `wear` is set (like `outfit with --wear`)."""
        today = self._today(now)
        _check_pick_day(day, today)
        occasion = clean_occasion(occasion)
        chosen = self.resolve(ids, names)
        with self._db() as closet:
            history = closet.history(day)
            current = closet.outfit_for(day)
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

    def morning_due(self, now: datetime | None = None) -> date | None:
        """The local day a morning pick should be made for now, or None: it must be due
        (`morning_day`), the day must have no outfit, there must be something to wear, and no
        claim for the day may be done or still running. Reads only; no network calls."""
        if not self.store.db_path.is_file():
            return None
        day = self.morning_day(now)
        if day is None:
            return None
        with self._db() as closet:
            if closet.outfit_for(day) is not None or not closet.items():
                return None
            row = closet.conn.execute(
                "SELECT lease_until, done FROM web_morning_runs WHERE owner = ? AND day = ?",
                (self.owner, day.isoformat()),
            ).fetchone()
        if row is not None and (row["done"] or row["lease_until"] > _utc_now()):
            return None
        return day

    def _claim_morning(self, day: date) -> str:
        """Take the day's morning claim; its token, or '' if the day has an outfit or another
        claim is done or still within its lease."""
        token = secrets.token_hex(8)
        lease_until = (datetime.now(UTC) + MORNING_LEASE).isoformat(timespec="seconds")
        with self._db() as closet:
            conn = closet.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                has_outfit = conn.execute(
                    "SELECT 1 FROM outfits WHERE day = ? AND kind != 'trip'", (day.isoformat(),)
                ).fetchone()
                row = conn.execute(
                    "SELECT lease_until, done FROM web_morning_runs WHERE owner = ? AND day = ?",
                    (self.owner, day.isoformat()),
                ).fetchone()
                if has_outfit or (
                    row is not None and (row["done"] or row["lease_until"] > _utc_now())
                ):
                    conn.rollback()
                    return ""
                conn.execute(
                    "INSERT OR REPLACE INTO web_morning_runs "
                    "(owner, day, created, token, lease_until, done) VALUES (?, ?, ?, ?, ?, 0)",
                    (self.owner, day.isoformat(), _utc_now(), token, lease_until),
                )
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
        return token

    def _end_claim(self, day: date, token: str, *, done: bool) -> None:
        """Mark a claim done (don't try the day again) or let it go (the next pass retries)."""
        with self._db() as closet:
            if done:
                closet.conn.execute(
                    "UPDATE web_morning_runs SET done = 1 "
                    "WHERE owner = ? AND day = ? AND token = ?",
                    (self.owner, day.isoformat(), token),
                )
            else:
                closet.conn.execute(
                    "DELETE FROM web_morning_runs WHERE owner = ? AND day = ? AND token = ? "
                    "AND done = 0",
                    (self.owner, day.isoformat(), token),
                )
            closet.conn.commit()

    def ensure_morning(self, now: datetime | None = None) -> OutfitEntry | None:
        """Make today's morning pick if it is due and the day has no outfit yet. Returns the
        new entry, or None when nothing was due, the day already had an outfit, or another
        request or the scheduler claimed the day first."""
        day = self.morning_due(now)
        if day is None:
            return None
        token = self._claim_morning(day)
        if not token:
            return None
        try:
            pick = self.pick(day, origin="morning", now=now, only_if_empty=True, claim=token)
        except (OutfitError, SuggestionError):
            self._end_claim(day, token, done=True)  # nothing suits: don't retry every minute
            return None
        except BaseException:
            self._end_claim(day, token, done=False)  # an unexpected failure: try again later
            raise
        if pick.entry is None:  # the day got an outfit meanwhile; nothing more to do
            self._end_claim(day, token, done=True)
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
    ):
        """`allowed_emails` is who the scheduler may pick for: the Access allowlist, or just
        the development identity. None (tests, tools) means every user with saved settings."""
        self.storage = storage
        self.catalog = catalog
        self.weather_get = weather_get
        self.llm_post = llm_post
        self.redactor = redactor
        self.allowed = (
            None if allowed_emails is None else frozenset(normalize(e) for e in allowed_emails)
        )
        self.workers = max(1, workers)
        self._pool: ThreadPoolExecutor | None = None
        self._running: set[str] = set()
        self._lock = threading.Lock()

    def for_user(self, identity: Identity) -> UserOutfits:
        return UserOutfits(
            self.storage.for_user(identity),
            self.catalog,
            weather_get=self.weather_get,
            llm_post=self.llm_post,
            redactor=self.redactor,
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
            return self.for_user(identity).ensure_morning(now) is not None
        except Exception as e:  # one user's failure must not stop the others
            log.warning("Morning pick failed for one user: %s", type(e).__name__)
            return False
        finally:
            with self._lock:
                self._running.discard(identity.email)

    def start_morning(self, now: datetime | None = None) -> list[Future[bool]]:
        """Check who is due, then hand their picks to the worker pool (at most `workers` at
        once). A user whose pick is still running isn't queued again. Returns the new jobs."""
        now = now or datetime.now(UTC)  # every job picks for the local day it was due on
        jobs = []
        for identity in self.due(now):
            with self._lock:
                if identity.email in self._running:
                    continue
                self._running.add(identity.email)
                if self._pool is None:
                    self._pool = ThreadPoolExecutor(self.workers, "morning-pick")
                pool = self._pool
            jobs.append(pool.submit(self._morning_job, identity, now))
        return jobs

    def run_morning(self, now: datetime | None = None) -> int:
        """One scheduler pass that waits for its picks. Returns how many were made."""
        made = sum(job.result() for job in self.start_morning(now))
        if made:
            log.info("Made %d morning outfit pick(s)", made)
        return made

    def loop(self, stop: threading.Event, every: float = MORNING_EVERY) -> None:
        """Check for due morning picks now and every `every` seconds until `stop` is set,
        without waiting for slow picks before the next check."""
        try:
            while True:
                try:
                    self.start_morning()
                except Exception as e:
                    log.warning("Morning check failed: %s", type(e).__name__)
                if stop.wait(every):
                    break
        finally:
            with self._lock:
                pool, self._pool = self._pool, None
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)

"""Daily outfits in `outfit web`: on-demand picks, re-picks, picks from a subset of items, the
morning auto-pick, worn and skip logging, and history, all per user.

Outfits live in the user's own `closet.db`, in the CLI's `outfits` table (`db.Outfit`), so the
variety rules read the same history the CLI writes. `web_outfits` adds what the web needs:

- a random `ref` (16 hex characters) per outfit for its URL, so another user's outfit is simply
  not found (404), even though both databases number outfits 1, 2, 3, ...;
- how the outfit was made (morning, on demand, re-pick, from items with you, logged by hand);
- the note shown when the offline rules picked it, and the weather line it was picked for.

`web_morning_runs` records each local day a morning pick ran for. The scheduler thread and page
views both call `ensure_morning`; whichever claims the day first picks, so a day never gets two
morning picks, and a day that already has an outfit gets none.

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
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from . import http, weather
from .access import Identity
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
    PRIMARY KEY (owner, day)
);
"""

ORIGINS = {
    "morning": "Morning pick",
    "pick": "Picked on request",
    "repick": "Re-picked",
    "with": "Picked from items with you",
    "manual": "Logged by you",
}
PICK_AHEAD = 15  # Open-Meteo forecasts reach 16 days out
LOG_BACK = 60  # how many days back worn items can be logged
HISTORY_LIMIT = 120
MAX_OCCASION = 300
MAX_SUBSET = 40
MAX_REF_TEXT = 120
FEELS_SHIFT = {"runs_cold": -8.0, "runs_warm": 8.0}  # °F the offline rules shift feels-like by
MORNING_EVERY = 60.0  # seconds between scheduler passes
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

    def _rows(self, closet: Closet, where: str, params: tuple, limit: int) -> list[OutfitEntry]:
        query = (
            "SELECT o.*, w.ref AS web_ref, w.origin AS web_origin, w.note AS web_note, "
            "w.weather AS web_weather, w.created AS web_created FROM outfits o "
            "LEFT JOIN web_outfits w ON w.outfit_id = o.id AND w.owner = ? "
            f"WHERE o.kind != 'trip' {where} ORDER BY o.day DESC, o.id DESC LIMIT ?"
        )
        rows = closet.conn.execute(query, (self.owner, *params, limit)).fetchall()
        missing = [row["id"] for row in rows if row["web_ref"] is None]
        if missing:  # an outfit written by something else (e.g. the CLI on this database)
            closet.conn.executemany(
                "INSERT OR IGNORE INTO web_outfits (outfit_id, owner, ref, created) "
                "VALUES (?, ?, ?, ?)",
                [(outfit_id, self.owner, _new_ref(), _utc_now()) for outfit_id in missing],
            )
            closet.conn.commit()
            rows = closet.conn.execute(query, (self.owner, *params, limit)).fetchall()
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

    def history(self, limit: int = HISTORY_LIMIT) -> list[OutfitEntry]:
        """Picks, worn outfits and skipped days, newest first."""
        if not self.store.db_path.is_file():
            return []
        with self._db() as closet:
            return self._rows(closet, "", (), limit)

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
    ) -> OutfitEntry | None:
        """Make `outfit` the day's outfit (replacing any other, as the CLI does) with its ref, in
        one transaction. With `only_if_empty` nothing is written if the day already has one."""
        conn = closet.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if (
                only_if_empty
                and conn.execute(
                    "SELECT 1 FROM outfits WHERE day = ? AND kind != 'trip'", (outfit.day,)
                ).fetchone()
            ):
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
            conn.rollback()
            raise
        return OutfitEntry(outfit, ref, origin, note, weather_line, created)

    def set_status(self, ref: str, status: str) -> OutfitEntry:
        """Confirm an outfit as worn, skip it (it won't count as worn), or put it back."""
        if status not in ("worn", "skipped", "planned"):
            raise OutfitError("Unknown outfit status.")
        entry = self.entry(ref)
        if status == "worn" and not entry.outfit.items:
            raise OutfitError("This day has no items to wear; log what you wore instead.")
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
            )
        assert entry is not None
        return entry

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
        avoid: list[str] = []
        if repick and current is not None:
            if current.status == "worn":
                raise OutfitError(
                    "This day's outfit is already logged as worn. Log what you actually wore "
                    "instead, or skip the day first.",
                    status=409,
                )
            avoid = current.items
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

    def ensure_morning(self, now: datetime | None = None) -> OutfitEntry | None:
        """Make today's morning pick if it is due and the day has no outfit yet. Returns the
        new entry, or None when nothing was due, the day already had an outfit, or another
        request or the scheduler claimed the day first."""
        if not self.store.db_path.is_file():
            return None
        day = self.morning_day(now)
        if day is None:
            return None
        with self._db() as closet:
            if closet.outfit_for(day) is not None or not closet.items():
                return None
            cur = closet.conn.execute(
                "INSERT OR IGNORE INTO web_morning_runs (owner, day, created) VALUES (?, ?, ?)",
                (self.owner, day.isoformat(), _utc_now()),
            )
            closet.conn.commit()
            if cur.rowcount != 1:
                return None
        try:
            pick = self.pick(day, origin="morning", now=now, only_if_empty=True)
        except (OutfitError, SuggestionError):
            return None  # nothing suits: keep the claim, so it isn't retried every minute
        except BaseException:
            with self._db() as closet:  # an unexpected failure: let the next pass try again
                closet.conn.execute(
                    "DELETE FROM web_morning_runs WHERE owner = ? AND day = ?",
                    (self.owner, day.isoformat()),
                )
                closet.conn.commit()
            raise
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
    ):
        self.storage = storage
        self.catalog = catalog
        self.weather_get = weather_get
        self.llm_post = llm_post
        self.redactor = redactor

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
                if user_dir_name(identity) == db_path.parent.name:  # never someone else's folder
                    found.append(identity)
        return found

    def run_morning(self, now: datetime | None = None) -> int:
        """One scheduler pass: make every due morning pick. Returns how many were made."""
        made = 0
        for identity in self.users():
            try:
                if self.for_user(identity).ensure_morning(now) is not None:
                    made += 1
            except Exception as e:  # one user's failure must not stop the others
                log.warning("Morning pick failed for one user: %s", type(e).__name__)
        if made:
            log.info("Made %d morning outfit pick(s)", made)
        return made

    def loop(self, stop: threading.Event, every: float = MORNING_EVERY) -> None:
        while not stop.wait(every):
            self.run_morning()

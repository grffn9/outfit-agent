"""Per-user isolated SQLite records and data directories for `outfit web`.

Each verified user identity gets its own directory under `OUTFIT_WEB_DATA` (default `data/web`):
    users/<sha256_prefix>/
        closet.db
        photos/
        outfits/
        trips/
        shopping/

Every database row is also stamped and queried with `owner = canonical_owner(identity)`, and
every encrypted key is authenticated with `owner` as associated data.

Preferences (location, country, units, clock, timezone, morning time and style) live in the
same per-user database, one row per owner. `UserContext` turns them into what the rest of the web
app needs: the place to look up weather for, temperatures and times shown the user's way, and
the profile and style lines for outfit prompts.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, date, datetime, time, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import http, weather
from .access import Identity
from .config import Config
from .db import SCHEMA as CLOSET_SCHEMA
from .recommend import MAX_STYLE
from .recommend import Context as OutfitContext
from .secrets_box import SecretBox, SecretError, mask_secret
from .web_ai import (
    MAX_KEY,
    PLANS,
    KeyCheckResult,
    ProviderCatalog,
    UserCredential,
    load_catalog,
    usable_key,
)
from .web_profile import ProfileClient, ProfileUnreachableError

WEB_SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_keys (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    encrypted_key TEXT NOT NULL,
    position INTEGER NOT NULL,
    last_status TEXT NOT NULL DEFAULT '',
    last_message TEXT NOT NULL DEFAULT '',
    discovered_models TEXT NOT NULL DEFAULT '[]',
    checked_at TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS provider_keys_owner_pos ON provider_keys (owner, position);
CREATE TABLE IF NOT EXISTS user_preferences (
    owner TEXT PRIMARY KEY,
    location TEXT NOT NULL DEFAULT '',
    country TEXT NOT NULL DEFAULT 'US',
    units TEXT NOT NULL DEFAULT 'us',
    clock TEXT NOT NULL DEFAULT '12',
    timezone TEXT NOT NULL DEFAULT 'UTC',
    morning_time TEXT NOT NULL DEFAULT '07:00',
    style TEXT NOT NULL DEFAULT '',
    fit TEXT NOT NULL DEFAULT '',
    warmth TEXT NOT NULL DEFAULT 'neutral',
    colors TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    updated TEXT NOT NULL DEFAULT ''
);
"""

KEY_ID_PREFIX = "key_"


class KeyNotFoundError(LookupError):
    """Raised when a key ID does not exist in the current user's scope."""


class KeyValidationError(ValueError):
    """Raised when key form input is invalid."""


class KeyChangedError(RuntimeError):
    """The key or provider changed while its verification request was in flight."""


class PreferencesValidationError(ValueError):
    """Raised when settings form input is invalid; `errors` maps field name -> message."""

    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(errors.values()))
        self.errors = errors


# ---- preferences ---------------------------------------------------------------------------

UNIT_CHOICES = (
    ("us", "US (°F, mph, inches)"),
    ("metric", "Metric (°C, km/h, mm)"),
)
CLOCK_CHOICES = (
    ("12", "12-hour (6:15 am)"),
    ("24", "24-hour (06:15)"),
)
WARMTH_CHOICES = (
    ("neutral", "No preference"),
    ("runs_cold", "Runs cold (dress me warmer)"),
    ("runs_warm", "Runs warm (dress me lighter)"),
)
WARMTH_PROMPTS = {
    "runs_cold": "runs cold; lean one step warmer than the feels-like temperature suggests",
    "runs_warm": "runs warm; lean one step lighter than the feels-like temperature suggests",
}
FEELS_SHIFT = {"runs_cold": -8.0, "runs_warm": 8.0}  # °F the offline rules shift feels-like by
MAX_LOCATION = 100
MAX_FIT = 200
MAX_COLORS = 200
MAX_NOTES = 1000
DEFAULT_TIMEZONE = "UTC"
DEFAULT_MORNING = "07:00"
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_COUNTRY = re.compile(r"[A-Z]{2}")
_MORNING = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?")


@dataclass(frozen=True)
class Preferences:
    """A user's saved settings. Every field is already cleaned (see `clean_preferences`)."""

    location: str = ""  # ZIP / postal code or a place name, e.g. "10001" or "Boston, MA"
    country: str = "US"  # ISO 3166 alpha-2 code used for postal lookups
    units: str = "us"  # "us" or "metric"
    clock: str = "12"  # "12" or "24"
    timezone: str = DEFAULT_TIMEZONE  # IANA name
    morning_time: str = DEFAULT_MORNING  # HH:MM local time for the daily pick
    style: str = ""
    fit: str = ""
    warmth: str = "neutral"  # see WARMTH_CHOICES
    colors: str = ""  # comma-separated
    notes: str = ""  # free-form style notes for the stylist
    updated: str = ""

    def feels_shift(self) -> float:
        return FEELS_SHIFT.get(self.warmth, 0.0)

    def color_list(self) -> tuple[str, ...]:
        return tuple(c.strip() for c in self.colors.split(",") if c.strip())


PREFERENCE_FIELDS = tuple(f.name for f in fields(Preferences) if f.name != "updated")


def _one_line(text: object, name: str, limit: int, errors: dict[str, str]) -> str:
    value = " ".join(str(text or "").split())
    if _CONTROL.search(value):
        errors[name] = f"{name.replace('_', ' ').capitalize()} contains invalid characters."
    elif len(value) > limit:
        errors[name] = f"{name.replace('_', ' ').capitalize()} must be {limit} characters or fewer."
    return value


def _clean_country(text: object, errors: dict[str, str]) -> str:
    value = str(text or "").strip().upper() or "US"
    value = weather.COUNTRY_ALIASES.get(value, value)
    if not _COUNTRY.fullmatch(value):
        errors["country"] = "Country must be a two-letter code such as US, GB or DE."
    return value


def _clean_choice(
    text: object, name: str, choices: tuple[tuple[str, str], ...], errors: dict[str, str]
) -> str:
    value = re.sub(r"[\s-]+", "_", str(text or "").strip().lower())
    allowed = {v for v, _ in choices}
    if value not in allowed:
        errors[name] = f"Choose one of the listed {name} options."
        return choices[0][0]
    return value


def _clean_timezone(text: object, errors: dict[str, str]) -> str:
    value = str(text or "").strip() or DEFAULT_TIMEZONE
    if len(value) > 64 or _CONTROL.search(value) or ".." in value or value.startswith("/"):
        errors["timezone"] = "Timezone should be a name like America/New_York."
        return DEFAULT_TIMEZONE
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        errors["timezone"] = "Timezone should be a name like America/New_York."
        return DEFAULT_TIMEZONE
    return value


def small_number(text: str) -> int | None:
    """A whole number of up to 6 plain digits from a form or URL, else None. `str.isdigit()` alone
    also accepts characters such as "\u00b2", and numbers so long that `int()` refuses them."""
    return int(text) if text.isascii() and text.isdigit() and len(text) < 7 else None


def _clean_morning(text: object, errors: dict[str, str]) -> str:
    value = str(text or "").strip() or DEFAULT_MORNING
    m = _MORNING.fullmatch(value)
    if (
        not m
        or int(m.group(1)) > 23
        or int(m.group(2)) > 59
        or (m.group(3) is not None and int(m.group(3)) > 59)
    ):
        errors["morning_time"] = "Morning time should be a time like 07:00."
        return DEFAULT_MORNING
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"


def _clean_colors(text: object, errors: dict[str, str]) -> str:
    parts = [" ".join(p.split()) for p in re.split(r"[,;\n]+", str(text or ""))]
    value = ", ".join(dict.fromkeys(p for p in parts if p))
    return _one_line(value, "colors", MAX_COLORS, errors)


def _clean_notes(text: object, errors: dict[str, str]) -> str:
    lines = [" ".join(line.split()) for line in str(text or "").replace("\r", "").split("\n")]
    value = "\n".join(line for line in lines if line).strip()
    if _CONTROL.search(value):
        errors["notes"] = "Style notes contain invalid characters."
    elif len(value) > MAX_NOTES:
        errors["notes"] = f"Style notes must be {MAX_NOTES} characters or fewer."
    return value


def clean_preferences(raw: Mapping[str, object], current: Preferences | None = None) -> Preferences:
    """Validate settings input. Fields missing from `raw` keep their `current` value; raises
    PreferencesValidationError listing every bad field."""
    base = current or Preferences()
    merged = {name: raw[name] if name in raw else getattr(base, name) for name in PREFERENCE_FIELDS}
    errors: dict[str, str] = {}
    cleaned = Preferences(
        location=_one_line(merged["location"], "location", MAX_LOCATION, errors),
        country=_clean_country(merged["country"], errors),
        units=_clean_choice(merged["units"], "units", UNIT_CHOICES, errors),
        clock=_clean_choice(merged["clock"], "clock", CLOCK_CHOICES, errors),
        timezone=_clean_timezone(merged["timezone"], errors),
        morning_time=_clean_morning(merged["morning_time"], errors),
        style=_one_line(merged["style"], "style", MAX_STYLE, errors),
        fit=_one_line(merged["fit"], "fit", MAX_FIT, errors),
        warmth=_clean_choice(merged["warmth"], "warmth", WARMTH_CHOICES, errors),
        colors=_clean_colors(merged["colors"], errors),
        notes=_clean_notes(merged["notes"], errors),
        updated=base.updated,
    )
    if errors:
        raise PreferencesValidationError(errors)
    return cleaned


def _clock_text(moment: time | datetime, clock: str) -> str:
    if clock == "24":
        return f"{moment.hour:02d}:{moment.minute:02d}"
    suffix = "am" if moment.hour < 12 else "pm"
    return f"{moment.hour % 12 or 12}:{moment.minute:02d} {suffix}"


@dataclass(frozen=True)
class UserContext:
    """Per-request view of one verified user's settings, for weather, times and prompts."""

    owner: str
    preferences: Preferences

    @property
    def location(self) -> str:
        return self.preferences.location

    @property
    def country(self) -> str:
        return self.preferences.country

    @property
    def units(self) -> str:
        return self.preferences.units

    @property
    def clock(self) -> str:
        return self.preferences.clock

    @property
    def timezone(self) -> str:
        return self.preferences.timezone

    @property
    def tz(self) -> tzinfo:
        try:
            return ZoneInfo(self.preferences.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo(DEFAULT_TIMEZONE)

    @property
    def morning(self) -> time:
        hour, minute = self.preferences.morning_time.split(":")
        return time(int(hour), int(minute), tzinfo=self.tz)

    @property
    def style(self) -> str:
        return self.preferences.style

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def today(self) -> date:
        return self.now().date()

    def local(self, moment: datetime) -> datetime:
        """An aware datetime in the user's timezone (naive ones are taken as UTC)."""
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=ZoneInfo("UTC"))
        return moment.astimezone(self.tz)

    def format_time(self, moment: time | datetime) -> str:
        """'6:15 am' or '06:15', in the user's timezone when given an aware datetime."""
        if isinstance(moment, datetime):
            moment = self.local(moment)
        return _clock_text(moment, self.clock)

    def format_datetime(self, moment: datetime | str) -> str:
        """'YYYY-MM-DD 6:15 am' or 'YYYY-MM-DD 06:15' in the user's timezone and clock."""
        if isinstance(moment, str):
            moment = datetime.fromisoformat(moment)
        local = self.local(moment)
        return f"{local.date().isoformat()} {self.format_time(local)}"

    def temp(self, fahrenheit: float) -> str:
        return weather.temp_text(fahrenheit, self.units)

    @property
    def degree_sign(self) -> str:
        return "°C" if self.units == "metric" else "°F"

    def place(self, get: weather.Getter = http.get_json) -> weather.Place:
        """Look up the saved location (ZIP or city) in the saved country."""
        return weather.geocode(self.location, self.country, get, country_only=True)

    def day_weather(
        self, raw: dict, day: date, start_hour: int = 7, end_hour: int = 22
    ) -> weather.DayWeather:
        """Summarize an Open-Meteo forecast in the user's units and clock."""
        return weather.summarize_day(raw, day, start_hour, end_hour, self.units, self.clock)

    def profile_text(self) -> str:
        """The 'About the user' line for outfit prompts."""
        p = self.preferences
        parts = []
        if p.fit:
            parts.append(f"Fit: {p.fit}.")
        if p.warmth in WARMTH_PROMPTS:
            parts.append(f"Warmth: {WARMTH_PROMPTS[p.warmth]}.")
        if p.colors:
            parts.append(f"Favorite colors: {p.colors}.")
        if p.notes:
            parts.append(f"Notes: {' '.join(p.notes.split())}")
        return " ".join(parts)

    def outfit_context(self, day: date | None = None, **extra) -> OutfitContext:
        """A recommend.Context carrying the user's place, profile and style."""
        return OutfitContext(
            day=day or self.today(),
            place=self.location,
            profile=self.profile_text(),
            style=self.style,
            **extra,
        )

    def apply_to(self, config: Config) -> Config:
        """A copy of a CLI Config with this user's location, units, clock, timezone and
        profile, so shared CLI code paths answer in the user's settings."""
        return replace(
            config,
            zip=self.location,
            country=self.country,
            units=self.units,
            clock=self.clock,
            tz=self.tz,
            profile=self.profile_text(),
        )


@dataclass(frozen=True)
class KeyForTest:
    id: str
    provider: str
    encrypted_key: str = field(repr=False)
    plaintext: str = field(repr=False)


@dataclass(frozen=True)
class StoredKey:
    """Safe view of a user's stored provider key; never carries the plaintext secret. One saved
    under another `APP_SECRET_KEY` is not `readable`, and can only be replaced or removed."""

    id: str
    owner: str
    provider: str
    model: str
    masked_key: str
    position: int
    last_status: str = ""
    last_message: str = ""
    discovered_models: tuple[str, ...] = ()
    checked_at: str = ""
    created: str = ""
    updated: str = ""
    readable: bool = True


def canonical_owner(identity: Identity) -> str:
    """Normalized owner key for a verified user identity."""
    if not identity.is_user:
        raise PermissionError("A verified user email identity is required")
    return f"user:{identity.email.strip().casefold()}"


def user_dir_name(identity: Identity) -> str:
    """Filesystem-safe, opaque directory name scoped to one verified user."""
    owner = canonical_owner(identity)
    return hashlib.sha256(owner.encode("utf-8")).hexdigest()[:32]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _new_key_id() -> str:
    return f"{KEY_ID_PREFIX}{secrets.token_hex(8)}"


def _clean_model(model: str | None) -> str:
    text = (model or "").strip()
    if len(text) > 200:
        raise KeyValidationError("Model name must be 200 characters or fewer.")
    if any(ord(ch) < 32 for ch in text):
        raise KeyValidationError("Model name contains invalid control characters.")
    return text


def _clean_api_key(api_key: str | None) -> str:
    text = (api_key or "").strip()
    if not text:
        raise KeyValidationError("API key is required.")
    if len(text) > MAX_KEY:
        raise KeyValidationError("API key is too long.")
    if not usable_key(text):
        raise KeyValidationError(
            "That API key has a space, line break or symbol that keys don't use, such as the "
            "\u2026 in a shortened key. Copy the whole key again from the provider."
        )
    return text


@dataclass
class UserStorage:
    """Isolated SQLite store and directories for a single verified user."""

    identity: Identity
    root: Path
    crypto: SecretBox = field(repr=False)
    catalog: ProviderCatalog = field(default_factory=load_catalog, repr=False)
    profile: ProfileClient | None = field(default=None, repr=False)
    # Whether the last look at the person's AI profile failed, for the note on the page.
    profile_down: bool = field(default=False, init=False)

    @property
    def owner(self) -> str:
        return canonical_owner(self.identity)

    @property
    def db_path(self) -> Path:
        return self.root / "closet.db"

    @property
    def photos_dir(self) -> Path:
        return self.root / "photos"

    @property
    def outfits_dir(self) -> Path:
        return self.root / "outfits"

    @property
    def trips_dir(self) -> Path:
        return self.root / "trips"

    @property
    def shopping_dir(self) -> Path:
        return self.root / "shopping"

    def ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for sub in (self.photos_dir, self.outfits_dir, self.trips_dir, self.shopping_dir):
            sub.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> sqlite3.Connection:
        self.ensure_dirs()
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.executescript(CLOSET_SCHEMA)
        conn.executescript(WEB_SCHEMA)
        return conn

    def _aad(self) -> str:
        return f"{self.owner}:provider_key"

    def _row_to_stored(self, row: sqlite3.Row) -> StoredKey:
        try:
            masked = mask_secret(self.crypto.decrypt(row["encrypted_key"], context=self._aad()))
            readable = True
        except SecretError:
            masked, readable = "", False
        try:
            models = tuple(str(m) for m in json.loads(row["discovered_models"] or "[]"))
        except (ValueError, TypeError):
            models = ()
        return StoredKey(
            id=row["id"],
            owner=row["owner"],
            provider=row["provider"],
            model=row["model"],
            masked_key=masked,
            position=int(row["position"]),
            last_status=row["last_status"],
            last_message=row["last_message"],
            discovered_models=models,
            checked_at=row["checked_at"],
            created=row["created"],
            updated=row["updated"],
            readable=readable,
        )

    def get_preferences(self) -> Preferences:
        """This user's saved settings, or the defaults when nothing is saved yet."""
        if not self.db_path.is_file():
            return Preferences()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM user_preferences WHERE owner = ?", (self.owner,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return Preferences()
        stored = {name: row[name] for name in PREFERENCE_FIELDS}
        try:
            prefs = clean_preferences(stored)
        except PreferencesValidationError:
            prefs = Preferences(**{k: v for k, v in stored.items() if isinstance(v, str)})
        return replace(prefs, updated=row["updated"])

    def save_preferences(self, raw: Mapping[str, object]) -> Preferences:
        """Validate and store settings for this user only; fields not in `raw` are kept."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM user_preferences WHERE owner = ?", (self.owner,)
            ).fetchone()
            current = (
                Preferences(**{name: row[name] for name in PREFERENCE_FIELDS})
                if row is not None
                else Preferences()
            )
            prefs = replace(clean_preferences(raw, current), updated=_now())
            columns = (*PREFERENCE_FIELDS, "updated")
            values = [getattr(prefs, name) for name in columns]
            conn.execute(
                f"INSERT INTO user_preferences (owner, {', '.join(columns)}) "
                f"VALUES (?, {', '.join('?' for _ in columns)}) "
                f"ON CONFLICT(owner) DO UPDATE SET "
                f"{', '.join(f'{c} = excluded.{c}' for c in columns)}",
                (self.owner, *values),
            )
            conn.commit()
            return prefs
        finally:
            conn.close()

    def context(self) -> UserContext:
        return UserContext(owner=self.owner, preferences=self.get_preferences())

    def has_keys(self) -> bool:
        """Whether any key is saved, without decrypting one."""
        if not self.db_path.is_file():
            return False
        with closing(self._connect()) as conn:
            sql = "SELECT 1 FROM provider_keys WHERE owner = ? LIMIT 1"
            return conn.execute(sql, (self.owner,)).fetchone() is not None

    def list_keys(self) -> list[StoredKey]:
        if not self.db_path.is_file():
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM provider_keys WHERE owner = ? ORDER BY position ASC, created ASC",
                (self.owner,),
            ).fetchall()
            return [self._row_to_stored(r) for r in rows]
        finally:
            conn.close()

    def get_key(self, key_id: str) -> StoredKey:
        if not key_id or not self.db_path.is_file():
            raise KeyNotFoundError(f"no key {key_id}")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM provider_keys WHERE id = ? AND owner = ?",
                (key_id, self.owner),
            ).fetchone()
            if row is None:
                raise KeyNotFoundError(f"no key {key_id}")
            return self._row_to_stored(row)
        finally:
            conn.close()

    def decrypt_key(self, key_id: str) -> KeyForTest:
        """Read the provider and the exact encrypted credential being verified together."""
        if not key_id or not self.db_path.is_file():
            raise KeyNotFoundError(f"no key {key_id}")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM provider_keys WHERE id = ? AND owner = ?",
                (key_id, self.owner),
            ).fetchone()
            if row is None:
                raise KeyNotFoundError(f"no key {key_id}")
            plaintext = self.crypto.decrypt(row["encrypted_key"], context=self._aad())
            return KeyForTest(key_id, row["provider"], row["encrypted_key"], plaintext)
        finally:
            conn.close()

    def credentials(self) -> list[UserCredential]:
        """This user's decrypted provider keys in their fallback order, then their AI profile's
        keys for providers with none here, for model calls made on their behalf. Never shown or
        logged; callers wrap use in `SecretRedactingFilter`. A key that can't be decrypted is
        left out, and raises `SecretError` only when there is nothing else to use. A profile
        outage only sets `profile_down`; it never raises."""
        saved, unreadable = self._saved_credentials()
        here = {cred.provider for cred in saved}
        found = saved + [cred for cred in self.profile_keys() if cred.provider not in here]
        if unreadable is not None and not found:
            raise unreadable
        return found

    def _saved_credentials(self) -> tuple[list[UserCredential], SecretError | None]:
        """The readable keys saved here and the error from one that can't be decrypted, if any."""
        if not self.db_path.is_file():
            return [], None
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT provider, model, encrypted_key FROM provider_keys WHERE owner = ? "
                "ORDER BY position ASC, created ASC",
                (self.owner,),
            ).fetchall()
        finally:
            conn.close()
        saved: list[UserCredential] = []
        unreadable = None
        for row in rows:
            try:
                key = self.crypto.decrypt(row["encrypted_key"], context=self._aad())
            except SecretError as e:
                unreadable = e
                continue
            saved.append(UserCredential(row["provider"], row["model"], key))
        return saved, unreadable

    def profile_keys(self) -> list[UserCredential]:
        """The keys in this person's AI profile that this app knows how to name, the owner's
        plans included; empty when profiles are off, and when the profile can't be reached
        (`profile_down`)."""
        self.profile_down = False
        if self.profile is None:
            return []
        try:
            found = self.profile.keys(self.identity.email)
        except ProfileUnreachableError:
            self.profile_down = True
            return []
        known = {PLANS, *(spec.id for spec in self.catalog.providers)}
        return [cred for cred in found if cred.provider in known]

    @property
    def shared_ai_email(self) -> str:
        """Who to ask the owner's shared AI for, after `credentials()`. "" while the person's AI
        profile can't be reached: they may have keys there, and an outage mustn't move them onto
        the owner's AI without saying so."""
        return "" if self.profile_down else self.identity.email

    def profile_note(self, so: str, gain: str) -> str:
        """Why there was no key to use, for the note on a page; "" when profiles are off."""
        if self.profile is None:
            return ""
        if self.profile_down:
            return f"Your AI profile couldn't be reached, so {so}. Try again in a few minutes."
        return (
            f"No AI key this app can use is saved here or in your AI profile, so {so}. "
            f"Add one in either place {gain}."
        )

    def outage_notes(self) -> list[str]:
        """What to add when the keys saved here were tried and failed: the profile might have
        had one that works."""
        if not self.profile_down:
            return []
        return ["Your AI profile couldn't be reached, so only the keys saved here were tried."]

    def add_key(self, provider: str, api_key: str, model: str = "") -> StoredKey:
        try:
            canonical_provider = self.catalog.normalize(provider)
        except ValueError as e:
            raise KeyValidationError(str(e)) from None
        cleaned_key = _clean_api_key(api_key)
        cleaned_model = _clean_model(model)
        encrypted = self.crypto.encrypt(cleaned_key, context=self._aad())
        now = _now()
        key_id = _new_key_id()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT COALESCE(MAX(position), 0) AS max_pos FROM provider_keys WHERE owner = ?",
                (self.owner,),
            ).fetchone()
            next_pos = int(row["max_pos"]) + 1 if row else 1
            conn.execute(
                "INSERT INTO provider_keys "
                "(id, owner, provider, model, encrypted_key, position, created, updated) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    key_id,
                    self.owner,
                    canonical_provider,
                    cleaned_model,
                    encrypted,
                    next_pos,
                    now,
                    now,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM provider_keys WHERE id = ? AND owner = ?",
                (key_id, self.owner),
            ).fetchone()
            assert saved is not None
            conn.commit()
            return self._row_to_stored(saved)
        finally:
            conn.close()

    def update_key(
        self,
        key_id: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        position: int | None = None,
    ) -> StoredKey:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM provider_keys WHERE id = ? AND owner = ?",
                (key_id, self.owner),
            ).fetchone()
            if row is None:
                raise KeyNotFoundError(f"no key {key_id}")

            new_provider = row["provider"]
            if provider is not None:
                try:
                    new_provider = self.catalog.normalize(provider)
                except ValueError as e:
                    raise KeyValidationError(str(e)) from None

            new_model = row["model"] if model is None else _clean_model(model)
            new_encrypted = row["encrypted_key"]
            last_status = row["last_status"]
            last_message = row["last_message"]
            discovered_models = row["discovered_models"]
            checked_at = row["checked_at"]

            if api_key is not None and api_key.strip():
                cleaned_key = _clean_api_key(api_key)
                new_encrypted = self.crypto.encrypt(cleaned_key, context=self._aad())
                last_status = ""
                last_message = ""
                discovered_models = "[]"
                checked_at = ""
            elif new_provider != row["provider"]:
                if all(p.id != row["provider"] for p in self.catalog.providers):
                    raise KeyValidationError("Enter a new API key for this provider.")
                last_status = ""
                last_message = ""
                discovered_models = "[]"
                checked_at = ""

            conn.execute(
                "UPDATE provider_keys SET provider = ?, model = ?, encrypted_key = ?, "
                "last_status = ?, last_message = ?, discovered_models = ?, checked_at = ?, "
                "updated = ? WHERE id = ? AND owner = ?",
                (
                    new_provider,
                    new_model,
                    new_encrypted,
                    last_status,
                    last_message,
                    discovered_models,
                    checked_at,
                    _now(),
                    key_id,
                    self.owner,
                ),
            )
            if position is not None:
                self._apply_position(conn, key_id, position)
            updated = conn.execute(
                "SELECT * FROM provider_keys WHERE id = ? AND owner = ?",
                (key_id, self.owner),
            ).fetchone()
            assert updated is not None
            conn.commit()
            return self._row_to_stored(updated)
        finally:
            conn.close()

    def move_key(
        self,
        key_id: str,
        *,
        direction: str | None = None,
        position: int | None = None,
    ) -> list[StoredKey]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT id FROM provider_keys WHERE owner = ? ORDER BY position ASC, created ASC",
                (self.owner,),
            ).fetchall()
            ids = [str(r["id"]) for r in rows]
            if key_id not in ids:
                raise KeyNotFoundError(f"no key {key_id}")
            idx = ids.index(key_id)

            if position is not None:
                target = max(0, min(len(ids) - 1, position - 1))
            elif direction == "up":
                target = max(0, idx - 1)
            elif direction == "down":
                target = min(len(ids) - 1, idx + 1)
            elif direction == "top":
                target = 0
            elif direction == "bottom":
                target = len(ids) - 1
            else:
                raise KeyValidationError("Specify direction (up, down, top, bottom) or position.")

            if target != idx:
                ids.pop(idx)
                ids.insert(target, key_id)
                now = _now()
                for pos, item_id in enumerate(ids, start=1):
                    conn.execute(
                        "UPDATE provider_keys SET position = ?, updated = ? "
                        "WHERE id = ? AND owner = ?",
                        (pos, now, item_id, self.owner),
                    )
            ordered = self._fetch_all(conn)
            conn.commit()
            return ordered
        finally:
            conn.close()

    def delete_key(self, key_id: str) -> None:
        if not key_id or not self.db_path.is_file():
            raise KeyNotFoundError(f"no key {key_id}")
        conn = self._connect()
        try:
            cur = conn.execute(
                "DELETE FROM provider_keys WHERE id = ? AND owner = ?",
                (key_id, self.owner),
            )
            if cur.rowcount == 0:
                raise KeyNotFoundError(f"no key {key_id}")
            self._renumber(conn)
            conn.commit()
        finally:
            conn.close()

    def record_test_result(self, credential: KeyForTest, result: KeyCheckResult) -> None:
        conn = self._connect()
        try:
            now = _now()
            cur = conn.execute(
                "UPDATE provider_keys SET last_status = ?, last_message = ?, "
                "discovered_models = ?, checked_at = ?, updated = ? WHERE id = ? AND owner = ? "
                "AND provider = ? AND encrypted_key = ?",
                (
                    result.status,
                    result.message,
                    json.dumps(list(result.models)),
                    now,
                    now,
                    credential.id,
                    self.owner,
                    credential.provider,
                    credential.encrypted_key,
                ),
            )
            if cur.rowcount == 0:
                exists = conn.execute(
                    "SELECT 1 FROM provider_keys WHERE id = ? AND owner = ?",
                    (credential.id, self.owner),
                ).fetchone()
                if exists is None:
                    raise KeyNotFoundError(f"no key {credential.id}")
                raise KeyChangedError
            conn.commit()
        finally:
            conn.close()

    def _apply_position(self, conn: sqlite3.Connection, key_id: str, position: int) -> None:
        rows = conn.execute(
            "SELECT id FROM provider_keys WHERE owner = ? ORDER BY position ASC, created ASC",
            (self.owner,),
        ).fetchall()
        ids = [str(r["id"]) for r in rows]
        if key_id not in ids:
            raise KeyNotFoundError(f"no key {key_id}")
        target = max(0, min(len(ids) - 1, position - 1))
        ids.remove(key_id)
        ids.insert(target, key_id)
        now = _now()
        for pos, item_id in enumerate(ids, start=1):
            conn.execute(
                "UPDATE provider_keys SET position = ?, updated = ? WHERE id = ? AND owner = ?",
                (pos, now, item_id, self.owner),
            )

    def _renumber(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            "SELECT id FROM provider_keys WHERE owner = ? ORDER BY position ASC, created ASC",
            (self.owner,),
        ).fetchall()
        now = _now()
        for pos, row in enumerate(rows, start=1):
            conn.execute(
                "UPDATE provider_keys SET position = ?, updated = ? WHERE id = ? AND owner = ?",
                (pos, now, row["id"], self.owner),
            )

    def _fetch_all(self, conn: sqlite3.Connection) -> list[StoredKey]:
        rows = conn.execute(
            "SELECT * FROM provider_keys WHERE owner = ? ORDER BY position ASC, created ASC",
            (self.owner,),
        ).fetchall()
        return [self._row_to_stored(r) for r in rows]


class WebStorage:
    """Root storage manager under `OUTFIT_WEB_DATA` producing per-user `UserStorage` scopes."""

    def __init__(
        self,
        base_dir: Path,
        crypto: SecretBox,
        catalog: ProviderCatalog | None = None,
        profile: ProfileClient | None = None,
    ):
        self.base_dir = Path(base_dir)
        self.crypto = crypto
        self.catalog = catalog or load_catalog()
        self.profile = profile

    def for_user(self, identity: Identity) -> UserStorage:
        folder = self.base_dir / "users" / user_dir_name(identity)
        return UserStorage(
            identity=identity,
            root=folder,
            crypto=self.crypto,
            catalog=self.catalog,
            profile=self.profile,
        )

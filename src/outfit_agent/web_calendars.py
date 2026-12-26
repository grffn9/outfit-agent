"""Per-user calendars in `outfit web`: private ICS links, uploaded `.ics` files, and read-only
Google Calendar and Microsoft Outlook connections, turned into the events of a day for picks.

Sources live in the user's own `closet.db` (`calendar_sources`), stamped with their owner and
addressed by random IDs, so another user's source is simply not found. What makes a source
secret is encrypted with `APP_SECRET_KEY` (`SecretBox`), bound to the owner and the source ID:
the ICS link (its path and query often carry an access token), the uploaded file, and the OAuth
access and refresh tokens. Pages show only the link's host with the rest masked, and logs name
at most the host.

OAuth uses the authorization-code flow with PKCE and a one-time `state`. The state is stored
(hashed) in the signed-in user's own database with the provider, the redirect URI and the
encrypted PKCE verifier, and expires after `STATE_TTL`; a callback whose state isn't in that
user's database (forged, expired, used already, or started by someone else) is refused. Only
read-only scopes are requested: `calendar.readonly` from Google and `Calendars.Read` (plus
`offline_access` for a refresh token) from Microsoft. Access tokens are refreshed when they are
about to expire or a calendar API answers 401; disconnecting deletes the tokens (and asks Google
to revoke them, unless another connection may use the same account), so nothing is imported
afterwards.

A connected account reads its main calendar until its owner chooses which of its calendars count
(`list_calendars`, `choose_calendars`). The choice is stored encrypted next to the tokens, and
only IDs the provider lists for that account are accepted.

Connections are named after their account, so two from one provider can be told apart. The
address comes with the calendar list, so it needs no further permission: the ID of Google's main
calendar, or the owner of Outlook's. It is stored encrypted next to the tokens, shown only to the
connection's owner and never logged. Until the provider says (`learn_accounts` asks for
connections made before addresses were kept), a connection is named by when it was made.

Calendar text is written by other people (anyone can send an invite), so event titles and
places are cleaned to one short line each and treated as data: the outfit prompt says so, and
web picks never give the model tools.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import socket
import sqlite3
import threading
import time as clock
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from http.client import HTTPException, InvalidURL
from pathlib import PurePath
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import http
from .events import (
    CalendarError,
    Event,
    _dedupe,
    _sort_key,
    over_by_morning,
    parse_calendar,
    parse_events,
)
from .http import FetchError
from .secrets_box import SecretError, SecretRedactingFilter, mask_secret
from .web_store import UserStorage

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS calendar_sources (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    kind TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    host TEXT NOT NULL DEFAULT '',
    secret TEXT NOT NULL DEFAULT '',
    chosen TEXT NOT NULL DEFAULT '',
    account TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    checked TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS calendar_sources_owner ON calendar_sources (owner, created);
CREATE TABLE IF NOT EXISTS calendar_oauth_states (
    state_hash TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    provider TEXT NOT NULL,
    verifier TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    expires TEXT NOT NULL
);
"""

ICS_URL, ICS_FILE, GOOGLE, MICROSOFT = "ics_url", "ics_file", "google", "microsoft"
# Columns added after the table was first created.
ADDED_COLUMNS = ("chosen", "account")
KINDS = (ICS_URL, ICS_FILE, GOOGLE, MICROSOFT)
SOURCE_ID = re.compile(r"cal_[0-9a-f]{16}")
STATE_TTL = timedelta(minutes=10)
MAX_PENDING_STATES = 20
MAX_SOURCES = 20
MAX_URL = 2048
MAX_LABEL = 80
MAX_UPLOAD = 1024 * 1024  # an uploaded .ics file
MAX_FEED = 5 * 1024 * 1024  # a downloaded ICS feed or API answer
MAX_TITLE = 160
MAX_PLACE = 120
MAX_EVENTS = 30  # events of one day given to a pick
MAX_CHOSEN = 20  # calendars read from one connected account
MAX_LIST_PAGES = 10  # pages of an account's calendar list
MAX_EVENT_PAGES = 10  # pages of one calendar's events for a day
MAX_ACCOUNT = 254  # an account's address
LEARN_BUDGET = 10  # seconds after which a page asks no further connection for its account
REFRESH_EARLY = 60  # seconds before expiry an access token is refreshed
TIMEOUT = 20
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")

Transport = Callable[..., tuple[int, bytes]]


class CalendarInputError(ValueError):
    """Bad form input; the message says what to fix."""


class CalendarNotFoundError(LookupError):
    """No such calendar source for this user."""


class OAuthStateError(ValueError):
    """A callback whose state wasn't issued to this user for this provider, or has expired."""


class OAuthError(RuntimeError):
    """The provider refused or couldn't be reached; the message names no secret."""


class ConnectionEndedError(OAuthError):
    """The saved connection no longer works; only connecting again helps."""


class ApiStatusError(OAuthError):
    """A calendar API answered something other than 200."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


# ---- providers -----------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    label: str
    auth_url: str
    token_url: str
    scope: str
    api_host: str
    extra_auth: tuple[tuple[str, str], ...] = ()
    revoke_url: str = ""


GOOGLE_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
MICROSOFT_SCOPE = "offline_access Calendars.Read"
GOOGLE_API = "https://www.googleapis.com/calendar/v3"
GRAPH_API = "https://graph.microsoft.com/v1.0"


def provider_spec(provider: str, tenant: str = "common") -> ProviderSpec:
    if provider == GOOGLE:
        return ProviderSpec(
            id=GOOGLE,
            label="Google Calendar",
            auth_url="https://accounts.google.com/o/oauth2/v2/auth",
            token_url="https://oauth2.googleapis.com/token",
            scope=GOOGLE_SCOPE,
            api_host="www.googleapis.com",
            extra_auth=(("access_type", "offline"), ("prompt", "consent")),
            revoke_url="https://oauth2.googleapis.com/revoke",
        )
    if provider == MICROSOFT:
        base = f"https://login.microsoftonline.com/{urllib.parse.quote(tenant, safe='')}"
        return ProviderSpec(
            id=MICROSOFT,
            label="Microsoft Outlook",
            auth_url=f"{base}/oauth2/v2.0/authorize",
            token_url=f"{base}/oauth2/v2.0/token",
            scope=MICROSOFT_SCOPE,
            api_host="graph.microsoft.com",
            extra_auth=(("response_mode", "query"), ("prompt", "select_account")),
        )
    raise ValueError(f"unknown calendar provider {provider!r}")


@dataclass(frozen=True)
class OAuthClient:
    """The app's own OAuth client for one provider, from the operator's environment."""

    provider: str
    client_id: str
    client_secret: str = field(repr=False)
    tenant: str = "common"

    @property
    def spec(self) -> ProviderSpec:
        return provider_spec(self.provider, self.tenant)


_TENANT = re.compile(r"[A-Za-z0-9.-]{1,100}")


def oauth_clients_from_env(env: Mapping[str, str]) -> tuple[OAuthClient, ...]:
    """Google and Microsoft clients that have both an ID and a secret. Raises ValueError when
    only one half of a pair is set, so a typo doesn't silently turn calendars off."""

    def get(name: str) -> str:
        return (env.get(name) or "").strip()

    clients = []
    for provider, prefix in ((GOOGLE, "GOOGLE"), (MICROSOFT, "MICROSOFT")):
        cid, secret = get(f"{prefix}_CLIENT_ID"), get(f"{prefix}_CLIENT_SECRET")
        if bool(cid) != bool(secret):
            missing = f"{prefix}_CLIENT_SECRET" if cid else f"{prefix}_CLIENT_ID"
            raise ValueError(f"{missing} is not set (both {prefix}_CLIENT_ID and the secret)")
        if not cid:
            continue
        tenant = (get("MICROSOFT_TENANT") or "common") if provider == MICROSOFT else "common"
        if not _TENANT.fullmatch(tenant):
            raise ValueError("MICROSOFT_TENANT should be common, organizations or a tenant ID")
        clients.append(OAuthClient(provider, cid, secret, tenant))
    return tuple(clients)


# ---- the network ---------------------------------------------------------------------------


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a feed's redirects only to other public https hosts, so a link can't bounce the
    server into a private network."""

    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlsplit(newurl)
        if parts.scheme.lower() != "https" or _blocked_host(parts.hostname or ""):
            raise FetchError(f"{http._host(req.full_url)} redirected to a non-public address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SafeRedirects, urllib.request.HTTPSHandler(context=http.TLS))


def fetch(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    data: bytes | None = None,
    timeout: int = TIMEOUT,
    limit: int = MAX_FEED,
) -> tuple[int, bytes]:
    """(status, body) for one request, HTTP errors included. Network errors raise FetchError
    naming only the host: never the path or query, which may hold a token."""
    host = http._host(url)
    hdrs = {"User-Agent": http.USER_AGENT, **(headers or {})}
    try:
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                status, body = resp.status, resp.read(limit + 1)
        except urllib.error.HTTPError as e:
            # Inside the outer try: reading the error's body can fail like any other read.
            try:
                return e.code, e.read(64 * 1024) if e.fp else b""
            finally:
                e.close()
    except (ValueError, InvalidURL):
        raise FetchError(f"not a valid URL (host: {host})") from None
    except urllib.error.URLError as e:
        reason = e.reason if isinstance(e.reason, str) else type(e.reason).__name__
        raise FetchError(f"could not reach {host}: {reason}") from None
    except (OSError, HTTPException) as e:
        raise FetchError(f"could not reach {host}: {type(e).__name__}") from None
    if len(body) > limit:
        raise FetchError(f"{host} sent more than {limit // (1024 * 1024)} MB")
    return status, body


# ---- input checks --------------------------------------------------------------------------


def clean_label(text: object, default: str = "") -> str:
    value = " ".join(_CONTROL.sub(" ", str(text or "")).split())
    if len(value) > MAX_LABEL:
        raise CalendarInputError(f"Keep the name to {MAX_LABEL} characters or fewer.")
    return value or default


def _blocked_host(host: str) -> bool:
    """Whether a host is written as a local name or a non-public address, in any spelling a
    connection would accept. Nothing is looked up, so a public name that resolves to a private
    address isn't caught."""
    name = urllib.parse.unquote(host)  # urllib decodes a host before connecting to it
    if name != host and any(c in name for c in ":/?#@%[]"):
        return True  # an encoded separator only hides where the host ends
    name = unicodedata.normalize("NFKC", name)
    try:
        name = name.encode("idna").decode("ascii")  # as a lookup reads it, other dots included
    except UnicodeError:
        pass
    name = name.strip("[]").lower().rstrip(".")
    if name in ("localhost", "") or name.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        try:  # short, decimal, octal and hex forms, such as 127.1
            ip = ipaddress.IPv4Address(socket.inet_aton(name))
        except OSError:
            return False
    return not ip.is_global


def clean_ics_url(text: object) -> str:
    """An https link to an ICS feed (webcal:// becomes https://), else CalendarInputError.
    Messages never repeat the link, which is a secret."""
    url = str(text or "").strip()
    if not url:
        raise CalendarInputError("Paste your calendar's private ICS link.")
    if len(url) > MAX_URL:
        raise CalendarInputError(f"That link is longer than {MAX_URL} characters.")
    if _CONTROL.search(url) or any(ch.isspace() for ch in url):
        raise CalendarInputError("That link has spaces or invisible characters in it.")
    url = re.sub(r"(?i)^webcal://", "https://", url)
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise CalendarInputError("That doesn't look like a web link.") from None
    if parts.scheme.lower() != "https":
        raise CalendarInputError("Use the https:// (or webcal://) link your calendar gives you.")
    if not host:
        raise CalendarInputError("That link has no host name.")
    if parts.username or parts.password:
        raise CalendarInputError("Links with a user name or password in them aren't supported.")
    if _blocked_host(host):
        raise CalendarInputError("That link points at a private or local address.")
    return url


def masked_link(url: str) -> str:
    """'https://host/••••••••': the host only, everything that may be a token hidden."""
    try:
        parts = urllib.parse.urlsplit(url)
        return f"{parts.scheme}://{parts.hostname}/••••••••"
    except ValueError:
        return "••••••••"


def read_upload(name: str, data: bytes) -> str:
    """The text of an uploaded `.ics` file, checked to be a calendar."""
    if not data:
        raise CalendarInputError("Choose a calendar file (.ics) to upload.")
    if len(data) > MAX_UPLOAD:
        raise CalendarInputError(f"Calendar files can be up to {MAX_UPLOAD // 1024} KB.")
    suffix = PurePath(name or "").suffix.lower()
    if suffix and suffix not in (".ics", ".ical", ".icalendar", ".ifb", ".txt"):
        raise CalendarInputError("Upload a calendar file ending in .ics.")
    text = data.decode("utf-8-sig", errors="replace")
    try:
        cal = parse_calendar(text)
    except ValueError:
        raise CalendarInputError("That file isn't a calendar (.ics) file.") from None
    if getattr(cal, "name", "") != "VCALENDAR":
        raise CalendarInputError("That file isn't a calendar (.ics) file.")
    return text


def _one_line(text: object, limit: int) -> str:
    value = " ".join(_CONTROL.sub(" ", str(text or "")).split())
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def clean_event(event: Event) -> Event:
    """Calendar text is untrusted: one short line each for the title and the place."""
    return replace(
        event,
        title=_one_line(event.title, MAX_TITLE) or "(no title)",
        location=_one_line(event.location, MAX_PLACE),
    )


# ---- provider answers ----------------------------------------------------------------------


def _zone(name: str | None) -> tzinfo:
    try:
        return ZoneInfo(name) if name else UTC
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


def _parse_moment(text: str, zone: str | None, tz: tzinfo) -> datetime:
    value = text.strip().replace("Z", "+00:00")
    value = re.sub(r"(\.\d{6})\d+", r"\1", value)  # Graph sends 7 fractional digits
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_zone(zone))
    return moment.astimezone(tz)


def _overlaps(begin: datetime | date, finish, lo: datetime, hi: datetime, day: date) -> bool:
    if isinstance(begin, datetime):
        if isinstance(finish, datetime) and (
            finish <= begin or over_by_morning(begin, finish, day)
        ):
            return False  # zero-length reminders and late tails, like the ICS reader
        end = finish if isinstance(finish, datetime) else begin + timedelta(minutes=1)
        return begin < hi and end > lo
    last = finish if isinstance(finish, date) and finish > begin else begin + timedelta(days=1)
    return begin <= day < last


def _declined_google(item: dict) -> bool:
    """Whether the calendar's owner said no: their own entry among the attendees."""
    attendees = item.get("attendees")
    return any(
        isinstance(a, dict) and a.get("self") is True and a.get("responseStatus") == "declined"
        for a in (attendees if isinstance(attendees, list) else [])
    )


def _declined_graph(item: dict) -> bool:
    status = item.get("responseStatus")
    return isinstance(status, dict) and status.get("response") == "declined"


def google_events(answer: object, day: date, tz: tzinfo) -> list[Event]:
    """Events of `day` from a Google Calendar `events.list` answer (singleEvents=true, so
    recurring events arrive as their occurrences), without those the user declined."""
    lo = datetime.combine(day, time(), tz)
    hi = datetime.combine(day + timedelta(days=1), time(), tz)
    out = []
    items = answer.get("items") if isinstance(answer, dict) else None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("status") == "cancelled":
            continue
        if _declined_google(item):
            continue
        start, end = item.get("start") or {}, item.get("end") or {}
        try:
            if start.get("dateTime"):
                begin = _parse_moment(start["dateTime"], start.get("timeZone"), tz)
                finish = (
                    _parse_moment(end["dateTime"], end.get("timeZone"), tz)
                    if end.get("dateTime")
                    else None
                )
            elif start.get("date"):
                begin = date.fromisoformat(start["date"])
                finish = date.fromisoformat(end["date"]) if end.get("date") else None
            else:
                continue
        except (ValueError, TypeError, AttributeError):
            continue
        if _overlaps(begin, finish, lo, hi, day):
            out.append(
                Event(
                    str(item.get("summary") or ""), begin, finish, str(item.get("location") or "")
                )
            )
    return out


def graph_events(answer: object, day: date, tz: tzinfo) -> list[Event]:
    """Events of `day` from a Microsoft Graph `calendarView` answer (occurrences of recurring
    events included), without those the user declined."""
    lo = datetime.combine(day, time(), tz)
    hi = datetime.combine(day + timedelta(days=1), time(), tz)
    out = []
    values = answer.get("value") if isinstance(answer, dict) else None
    for item in values if isinstance(values, list) else []:
        if not isinstance(item, dict) or item.get("isCancelled"):
            continue
        if _declined_graph(item):
            continue
        start, end = item.get("start") or {}, item.get("end") or {}
        try:
            if item.get("isAllDay"):
                begin = date.fromisoformat(str(start.get("dateTime", ""))[:10])
                finish = (
                    date.fromisoformat(str(end["dateTime"])[:10]) if end.get("dateTime") else None
                )
            else:
                begin = _parse_moment(str(start["dateTime"]), start.get("timeZone"), tz)
                finish = (
                    _parse_moment(str(end["dateTime"]), end.get("timeZone"), tz)
                    if end.get("dateTime")
                    else None
                )
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        place = item.get("location") or {}
        where = place.get("displayName", "") if isinstance(place, dict) else ""
        if _overlaps(begin, finish, lo, hi, day):
            out.append(Event(str(item.get("subject") or ""), begin, finish, str(where or "")))
    return out


@dataclass(frozen=True)
class AccountCalendar:
    """One calendar of a connected account."""

    id: str
    name: str
    main: bool = False
    account: str = ""  # the account's address, when this is its main calendar and it says


def _address(text: object) -> str:
    """An account address from a provider, or empty when it isn't one."""
    value = text if isinstance(text, str) else ""
    plain = "@" in value and not _CONTROL.search(value) and not any(c.isspace() for c in value)
    return value if plain and len(value) <= MAX_ACCOUNT else ""


def account_calendars(provider: str, answer: object) -> list[AccountCalendar]:
    """The calendars in one page of a Google `calendarList` or Graph `calendars` answer."""
    key = "items" if provider == GOOGLE else "value"
    rows = answer.get(key) if isinstance(answer, dict) else None
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            continue
        if provider == GOOGLE:
            name, main = row.get("summaryOverride") or row.get("summary"), row.get("primary")
            account = row["id"]
        else:
            name, main = row.get("name"), row.get("isDefaultCalendar")
            owner = row.get("owner")
            account = owner.get("address") if isinstance(owner, dict) else ""
        out.append(
            AccountCalendar(
                row["id"],
                _one_line(name, MAX_LABEL) or "(no name)",
                main is True,
                _address(account) if main is True else "",
            )
        )
    return out


# ---- storage -------------------------------------------------------------------------------


@dataclass(frozen=True)
class CalendarSource:
    """Safe view of one calendar source: never carries the link, file or tokens."""

    id: str
    kind: str
    label: str
    host: str = ""
    masked: str = ""
    status: str = ""
    message: str = ""
    checked: str = ""
    created: str = ""
    chosen: tuple[str, ...] = ()  # names of the account's chosen calendars; empty = main only
    account: str = ""  # the connected account's address, when the provider said

    @property
    def name(self) -> str:
        """The label, with what tells a connected account from another of the same provider."""
        if not self.is_oauth:
            return self.label
        return f"{self.label} ({self.account or f'connected {_moment_text(self.created)}'})"

    @property
    def is_oauth(self) -> bool:
        return self.kind in (GOOGLE, MICROSOFT)

    @property
    def kind_label(self) -> str:
        return {
            ICS_URL: "Private ICS link",
            ICS_FILE: "Uploaded file",
            GOOGLE: "Google Calendar (read-only)",
            MICROSOFT: "Microsoft Outlook (read-only)",
        }.get(self.kind, self.kind)


@dataclass
class DayEvents:
    events: list[Event] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _moment_text(stamp: str) -> str:
    """Like "Dec 3, 2026, 09:05:00 UTC", from a saved UTC time."""
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return "earlier"
    return f"{moment:%b} {moment.day}, {moment:%Y, %H:%M:%S} UTC"


def _hash(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


_REFRESH_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_REFRESH_GUARD = threading.Lock()


def _refresh_lock(owner: str, source_id: str) -> threading.Lock:
    with _REFRESH_GUARD:
        return _REFRESH_LOCKS.setdefault((owner, source_id), threading.Lock())


class UserCalendars:
    """One verified user's calendar sources (see the module docstring)."""

    def __init__(
        self,
        store: UserStorage,
        clients: Mapping[str, OAuthClient],
        *,
        transport: Transport | None = None,
        redactor: SecretRedactingFilter | None = None,
    ):
        self.store = store
        self.clients = dict(clients)
        self.transport = transport or fetch
        self.redactor = redactor or SecretRedactingFilter()

    @property
    def owner(self) -> str:
        return self.store.owner

    def _connect(self) -> sqlite3.Connection:
        conn = self.store._connect()
        conn.executescript(SCHEMA)
        for column in ADDED_COLUMNS:
            if self._has_column(conn, column):
                continue
            try:
                conn.execute(
                    f"ALTER TABLE calendar_sources ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
            except sqlite3.OperationalError:
                if not self._has_column(conn, column):  # else another request just added it
                    conn.close()
                    raise
        return conn

    @staticmethod
    def _has_column(conn: sqlite3.Connection, column: str) -> bool:
        return any(r["name"] == column for r in conn.execute("PRAGMA table_info(calendar_sources)"))

    def _aad(self, source_id: str) -> str:
        return f"{self.owner}:calendar:{source_id}"

    def _seal(self, source_id: str, plaintext: str) -> str:
        return self.store.crypto.encrypt(plaintext, context=self._aad(source_id))

    def _open(self, row: sqlite3.Row) -> str:
        return self.store.crypto.decrypt(row["secret"], context=self._aad(row["id"]))

    def _chosen_aad(self, source_id: str) -> str:
        return f"{self.owner}:calendar_choice:{source_id}"

    def _open_chosen(self, row: sqlite3.Row) -> list[AccountCalendar]:
        """The calendars chosen for a connected account; none means its main calendar."""
        if not row["chosen"]:
            return []
        saved = self.store.crypto.decrypt(row["chosen"], context=self._chosen_aad(row["id"]))
        return [AccountCalendar(c["id"], c["name"], c["main"]) for c in json.loads(saved)]

    def _account_aad(self, source_id: str) -> str:
        return f"{self.owner}:calendar_account:{source_id}"

    def _open_account(self, row: sqlite3.Row) -> str:
        """The saved address of a connected account; empty when it isn't known."""
        if not row["account"]:
            return ""
        try:
            return self.store.crypto.decrypt(row["account"], context=self._account_aad(row["id"]))
        except SecretError:
            return ""

    # ---- listing -----------------------------------------------------------------------------

    def _view(self, row: sqlite3.Row) -> CalendarSource:
        masked = ""
        chosen: tuple[str, ...] = ()
        try:
            if row["kind"] == ICS_URL:
                masked = masked_link(self._open(row))
            elif row["kind"] in (GOOGLE, MICROSOFT):
                tokens = json.loads(self._open(row))
                masked = mask_secret(tokens.get("refresh_token") or tokens.get("access_token", ""))
                chosen = tuple(c.name for c in self._open_chosen(row))
        except (SecretError, ValueError, AttributeError):
            masked = "•••••••• (can't be read with this server's APP_SECRET_KEY)"
        return CalendarSource(
            id=row["id"],
            kind=row["kind"],
            label=row["label"],
            host=row["host"],
            masked=masked,
            status=row["status"],
            message=row["message"],
            checked=row["checked"],
            created=row["created"],
            chosen=chosen,
            account=self._open_account(row),
        )

    def sources(self) -> list[CalendarSource]:
        if not self.store.db_path.is_file():
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM calendar_sources WHERE owner = ? ORDER BY created, id",
                (self.owner,),
            ).fetchall()
        finally:
            conn.close()
        return [self._view(r) for r in rows]

    def _row(self, conn: sqlite3.Connection, source_id: str) -> sqlite3.Row:
        if not SOURCE_ID.fullmatch(source_id or ""):
            raise CalendarNotFoundError(source_id)
        row = conn.execute(
            "SELECT * FROM calendar_sources WHERE id = ? AND owner = ?", (source_id, self.owner)
        ).fetchone()
        if row is None:
            raise CalendarNotFoundError(source_id)
        return row

    def get(self, source_id: str) -> CalendarSource:
        if not SOURCE_ID.fullmatch(source_id or "") or not self.store.db_path.is_file():
            raise CalendarNotFoundError(source_id)
        conn = self._connect()
        try:
            return self._view(self._row(conn, source_id))
        finally:
            conn.close()

    def _check_room(self, conn: sqlite3.Connection) -> None:
        """Raise CalendarInputError when this user can't save another calendar."""
        count = conn.execute(
            "SELECT COUNT(*) FROM calendar_sources WHERE owner = ?", (self.owner,)
        ).fetchone()[0]
        if count >= MAX_SOURCES:
            raise CalendarInputError(
                f"You can have up to {MAX_SOURCES} calendars; remove one first."
            )

    def _insert(self, kind: str, label: str, host: str, secret_text: str) -> str:
        source_id = f"cal_{secrets.token_hex(8)}"
        now = _now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._check_room(conn)
            conn.execute(
                "INSERT INTO calendar_sources (id, owner, kind, label, host, secret, created, "
                "updated) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source_id,
                    self.owner,
                    kind,
                    label,
                    host,
                    self._seal(source_id, secret_text),
                    now,
                    now,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return source_id

    def _record(self, source_id: str, status: str, message: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE calendar_sources SET status = ?, message = ?, checked = ? "
                "WHERE id = ? AND owner = ?",
                (status, message, _now(), source_id, self.owner),
            )
            conn.commit()
        finally:
            conn.close()

    # ---- ICS links and files -------------------------------------------------------------------

    def _download(self, url: str) -> str:
        with self.redactor.protect(url):
            status, body = self.transport(url, headers={"Accept": "text/calendar, */*"})
        if status != 200:
            raise FetchError(f"HTTP {status} from {http._host(url)}")
        return body.decode("utf-8-sig", errors="replace")

    def add_link(self, raw_url: object, raw_label: object = "") -> CalendarSource:
        """Save a private ICS link (encrypted), then read it once to say whether it works."""
        url = clean_ics_url(raw_url)
        host = http._host(url)
        label = clean_label(raw_label, default=f"Calendar from {host}")
        with self.redactor.protect(url):
            source_id = self._insert(ICS_URL, label, host, url)
            log.info("Calendar link added (host %s)", host)
            today = datetime.now(UTC).date()
            try:
                parse_events(self._download(url), today, today + timedelta(days=1), UTC)
                self._record(source_id, "ok", "Read just now.")
            except (FetchError, CalendarError) as e:
                log.info("Calendar link from %s couldn't be read: %s", host, type(e).__name__)
                self._record(source_id, "error", _safe_message(e, host))
        return self.get(source_id)

    def add_file(self, name: str, data: bytes, raw_label: object = "") -> CalendarSource:
        """Save an uploaded `.ics` file (encrypted)."""
        text = read_upload(name, data)
        stem = _one_line(PurePath(name or "").stem, MAX_LABEL - 10)
        label = clean_label(raw_label, default=f"{stem or 'Calendar'} (file)")
        source_id = self._insert(ICS_FILE, label, "", text)
        self._record(source_id, "ok", "Uploaded.")
        log.info("Calendar file uploaded (%d bytes)", len(data))
        return self.get(source_id)

    # ---- OAuth ---------------------------------------------------------------------------------

    def client(self, provider: str) -> OAuthClient:
        client = self.clients.get(provider)
        if client is None:
            raise OAuthError("That calendar service isn't set up on this server.")
        return client

    def start_oauth(self, provider: str, redirect_uri: str) -> str:
        """The provider's consent URL for a new read-only connection; remembers its state.
        Raises CalendarInputError when there is no room for another calendar."""
        client = self.client(provider)
        spec = client.spec
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = _b64(hashlib.sha256(verifier.encode("ascii")).digest())
        state_hash = _hash(state)
        expires = (datetime.now(UTC) + STATE_TTL).isoformat(timespec="seconds")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._check_room(conn)
            conn.execute(
                "DELETE FROM calendar_oauth_states WHERE owner = ? AND expires <= ?",
                (self.owner, _now()),
            )
            conn.execute(
                "DELETE FROM calendar_oauth_states WHERE owner = ? AND state_hash NOT IN ("
                "SELECT state_hash FROM calendar_oauth_states WHERE owner = ? "
                "ORDER BY expires DESC LIMIT ?)",
                (self.owner, self.owner, MAX_PENDING_STATES - 1),
            )
            conn.execute(
                "INSERT INTO calendar_oauth_states (state_hash, owner, provider, verifier, "
                "redirect_uri, expires) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    state_hash,
                    self.owner,
                    provider,
                    self.store.crypto.encrypt(
                        verifier, context=f"{self.owner}:calendar_state:{state_hash}"
                    ),
                    redirect_uri,
                    expires,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        params = {
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": spec.scope,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            **dict(spec.extra_auth),
        }
        return f"{spec.auth_url}?{urllib.parse.urlencode(params)}"

    def _take_state(self, provider: str, state: str) -> tuple[str, str]:
        """Use up a state issued to this user for `provider`: (PKCE verifier, redirect URI)."""
        if not state or len(state) > 200:
            raise OAuthStateError("missing state")
        state_hash = _hash(state)
        if not self.store.db_path.is_file():
            raise OAuthStateError("unknown state")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM calendar_oauth_states WHERE state_hash = ? AND owner = ?",
                (state_hash, self.owner),
            ).fetchone()
            if row is None or row["provider"] != provider:
                conn.rollback()
                raise OAuthStateError("unknown state")
            conn.execute(
                "DELETE FROM calendar_oauth_states WHERE state_hash = ? AND owner = ?",
                (state_hash, self.owner),
            )
            conn.commit()
        finally:
            conn.close()
        if row["expires"] <= _now():
            raise OAuthStateError("expired state")
        try:
            verifier = self.store.crypto.decrypt(
                row["verifier"], context=f"{self.owner}:calendar_state:{state_hash}"
            )
        except SecretError:
            raise OAuthStateError("unreadable state") from None
        return verifier, row["redirect_uri"]

    def _token_request(self, client: OAuthClient, form: dict[str, str]) -> dict:
        spec = client.spec
        body = urllib.parse.urlencode(
            {**form, "client_id": client.client_id, "client_secret": client.client_secret}
        ).encode("ascii")
        secret_values = [client.client_secret, *(v for k, v in form.items() if "token" in k)]
        with self.redactor.protect(*secret_values, form.get("code", "")):
            try:
                status, raw = self.transport(
                    spec.token_url,
                    method="POST",
                    data=body,
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Accept": "application/json",
                    },
                )
            except FetchError as e:
                raise OAuthError(f"{spec.label} couldn't be reached ({e}).") from None
        try:
            answer = json.loads(raw or b"{}")
        except ValueError:
            answer = {}
        if status != 200 or not isinstance(answer, dict) or not answer.get("access_token"):
            code = answer.get("error", "") if isinstance(answer, dict) else ""
            log.info("%s token request refused: HTTP %s %s", spec.label, status, _word(code))
            if code == "invalid_grant":
                raise ConnectionEndedError(
                    f"{spec.label} no longer accepts this connection; connect again."
                )
            raise OAuthError(f"{spec.label} didn't accept the sign-in (HTTP {status}).")
        return answer

    @staticmethod
    def _tokens_from(answer: dict, old: Mapping[str, object] | None = None) -> dict:
        try:
            lifetime = max(0, int(answer.get("expires_in") or 3600))
        except (TypeError, ValueError):
            lifetime = 3600
        previous = old or {}
        return {
            "access_token": str(answer["access_token"]),
            "refresh_token": str(answer.get("refresh_token") or previous.get("refresh_token", "")),
            "expires_at": clock.time() + lifetime,
            "scope": str(answer.get("scope") or previous.get("scope", "")),
        }

    def finish_oauth(
        self, provider: str, state: str, code: str = "", error: str = ""
    ) -> CalendarSource | None:
        """Complete a consent callback for this user. None when the user cancelled; raises
        OAuthStateError for a state this user wasn't given, OAuthError when the provider
        refuses, and CalendarInputError when the calendar limit was reached during the sign-in."""
        verifier, redirect_uri = self._take_state(provider, state)
        if error:
            log.info("Calendar connection cancelled at %s: %s", provider, _word(error))
            return None
        if not code or len(code) > 4096:
            raise OAuthError("The sign-in came back without an authorization code; try again.")
        client = self.client(provider)
        answer = self._token_request(
            client,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )
        tokens = self._tokens_from(answer)
        with self.redactor.protect(tokens["access_token"], tokens["refresh_token"]):
            secret_text = json.dumps(tokens)
            try:
                source_id = self._insert(
                    provider, client.spec.label, client.spec.api_host, secret_text
                )
            except CalendarInputError:
                # Revoking one token ends all of that Google account's tokens for this app, which
                # would break a connection the user already has to the same account.
                if provider == GOOGLE and not any(s.kind == GOOGLE for s in self.sources()):
                    self._revoke_google(secret_text)
                raise
            self._record(source_id, "ok", "Connected (read-only).")
            self._learn_account(source_id)
        log.info("%s connected (read-only)", client.spec.label)
        return self.get(source_id)

    def _save_tokens(self, source_id: str, tokens: dict) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE calendar_sources SET secret = ?, updated = ? WHERE id = ? AND owner = ?",
                (self._seal(source_id, json.dumps(tokens)), _now(), source_id, self.owner),
            )
            conn.commit()
        finally:
            conn.close()

    def _load_tokens(self, source_id: str) -> dict:
        conn = self._connect()
        try:
            row = self._row(conn, source_id)
        finally:
            conn.close()
        tokens = json.loads(self._open(row))
        if not isinstance(tokens, dict) or not tokens.get("access_token"):
            raise OAuthError("The saved connection can't be read; connect again.")
        return tokens

    def _refresh(self, provider: str, source_id: str, stale: str) -> dict:
        """A fresh access token, unless another request already refreshed the stale one."""
        with _refresh_lock(self.owner, source_id):
            tokens = self._load_tokens(source_id)
            if tokens["access_token"] != stale and tokens.get("expires_at", 0) > clock.time():
                return tokens
            if not tokens.get("refresh_token"):
                raise ConnectionEndedError("The connection has expired; connect again.")
            client = self.client(provider)
            form = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
            if provider == MICROSOFT:
                form["scope"] = client.spec.scope
            fresh = self._tokens_from(self._token_request(client, form), tokens)
            self._save_tokens(source_id, fresh)
            log.info("%s access token refreshed", client.spec.label)
            return fresh

    def _api_get(
        self, provider: str, source_id: str, url: str, headers: Mapping[str, str] | None = None
    ) -> object:
        """One calendar API answer, refreshing the access token when it is about to expire or is
        refused. Raises ApiStatusError for any other answer than 200."""
        tokens = self._load_tokens(source_id)
        if float(tokens.get("expires_at") or 0) - REFRESH_EARLY <= clock.time():
            tokens = self._refresh(provider, source_id, tokens["access_token"])
        status, body = self._send(url, tokens["access_token"], headers)
        if status == 401:  # revoked or expired early: refresh once and try again
            tokens = self._refresh(provider, source_id, tokens["access_token"])
            status, body = self._send(url, tokens["access_token"], headers)
        label = provider_spec(provider).label
        if status != 200:
            raise ApiStatusError(f"{label} answered HTTP {status}.", status)
        try:
            return json.loads(body)
        except ValueError:
            raise OAuthError(f"{label} sent an answer that couldn't be read.") from None

    def _send(self, url: str, token: str, headers: Mapping[str, str] | None) -> tuple[int, bytes]:
        with self.redactor.protect(token):
            return self.transport(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                    **(headers or {}),
                },
            )

    # ---- choosing an account's calendars -------------------------------------------------------

    def _account(self, source_id: str) -> CalendarSource:
        source = self.get(source_id)
        if not source.is_oauth:
            raise CalendarNotFoundError(source_id)
        return source

    def list_calendars(self, source_id: str) -> list[AccountCalendar]:
        """The calendars of a connected account, asked from the provider, main one first."""
        provider = self._account(source_id).kind
        if provider == GOOGLE:
            # reader: calendars shared as free/busy only have no titles to dress for
            query = {"maxResults": "250", "minAccessRole": "reader"}
            base = f"{GOOGLE_API}/users/me/calendarList"
        else:
            query = {"$top": "100", "$select": "id,name,isDefaultCalendar,owner"}
            base = f"{GRAPH_API}/me/calendars"
        url = f"{base}?{urllib.parse.urlencode(query)}"
        found: dict[str, AccountCalendar] = {}
        try:
            for _ in range(MAX_LIST_PAGES):
                answer = self._api_get(provider, source_id, url)
                found.update((c.id, c) for c in account_calendars(provider, answer))
                more = answer if isinstance(answer, dict) else {}
                if provider == GOOGLE:
                    if not (page := more.get("nextPageToken")):
                        break
                    url = f"{base}?{urllib.parse.urlencode({**query, 'pageToken': str(page)})}"
                else:
                    url = str(more.get("@odata.nextLink") or "")
                    if not url.startswith(f"{GRAPH_API}/"):  # only Graph may see the token
                        break
        except (FetchError, SecretError) as e:
            raise OAuthError(_safe_message(e, provider_spec(provider).api_host)) from None
        for main in (c for c in found.values() if c.main):
            self._save_account(source_id, main.account)
        return sorted(found.values(), key=lambda c: (not c.main, c.name.casefold()))

    def _save_account(self, source_id: str, account: str) -> None:
        """Keep the account's address, encrypted. An empty one is kept too, unless an address is
        known: it was asked for, and the provider doesn't say."""
        conn = self._connect()
        try:
            row = self._row(conn, source_id)
            if row["account"] and account in ("", self._open_account(row)):
                return
            conn.execute(
                "UPDATE calendar_sources SET account = ? WHERE id = ? AND owner = ?",
                (
                    self.store.crypto.encrypt(account, context=self._account_aad(source_id)),
                    source_id,
                    self.owner,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _learn_account(self, source_id: str) -> None:
        """Ask whose account a connection is; listing its calendars saves the answer. Not
        knowing changes only its name, so a failure is left for the next time."""
        try:
            self.list_calendars(source_id)
        except (OAuthError, CalendarNotFoundError, ValueError) as e:
            log.info("A calendar account couldn't be named: %s", type(e).__name__)

    def learn_accounts(self) -> None:
        """Name the connections made before their account was kept."""
        if not self.store.db_path.is_file():
            return
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id FROM calendar_sources WHERE owner = ? AND account = '' "
                "AND kind IN (?, ?) ORDER BY created, id",
                (self.owner, GOOGLE, MICROSOFT),
            ).fetchall()
        finally:
            conn.close()
        give_up = clock.monotonic() + LEARN_BUDGET
        for row in rows:
            if clock.monotonic() > give_up:
                break
            self._learn_account(row["id"])

    def chosen_ids(self, source_id: str) -> set[str]:
        """IDs of the calendars chosen for an account; empty when only its main one is read."""
        conn = self._connect()
        try:
            return {c.id for c in self._open_chosen(self._row(conn, source_id))}
        except (SecretError, ValueError):
            return set()
        finally:
            conn.close()

    def choose_calendars(self, source_id: str, ids: Iterable[str]) -> CalendarSource:
        """Read only these calendars of a connected account from now on."""
        wanted = set(ids)
        self._account(source_id)
        if not wanted:
            raise CalendarInputError(
                "Tick at least one calendar, or disconnect the account to stop reading it."
            )
        if len(wanted) > MAX_CHOSEN:
            raise CalendarInputError(f"Choose up to {MAX_CHOSEN} calendars from one account.")
        picked = [c for c in self.list_calendars(source_id) if c.id in wanted]
        if len(picked) != len(wanted):
            raise CalendarInputError(
                "A calendar you ticked is no longer in this account. Check the list and save again."
            )
        saved = json.dumps([{"id": c.id, "name": c.name, "main": c.main} for c in picked])
        conn = self._connect()
        try:
            changed = conn.execute(
                "UPDATE calendar_sources SET chosen = ?, updated = ? WHERE id = ? AND owner = ?",
                (
                    self.store.crypto.encrypt(saved, context=self._chosen_aad(source_id)),
                    _now(),
                    source_id,
                    self.owner,
                ),
            ).rowcount
            conn.commit()
        finally:
            conn.close()
        if not changed:  # disconnected while the provider was answering
            raise CalendarNotFoundError(source_id)
        log.info("Calendars chosen for a connected account (%d)", len(picked))
        return self.get(source_id)

    @staticmethod
    def _events_request(
        provider: str, calendar_id: str, day: date, tz: tzinfo
    ) -> tuple[str, dict[str, str]]:
        """(URL, extra headers) for a day of one calendar; an empty ID is the main calendar."""
        lo = datetime.combine(day, time(), tz).astimezone(UTC)
        hi = datetime.combine(day + timedelta(days=1), time(), tz).astimezone(UTC)
        stamp = "%Y-%m-%dT%H:%M:%SZ"
        if provider == GOOGLE:
            query = {
                "timeMin": lo.strftime(stamp),
                "timeMax": hi.strftime(stamp),
                "singleEvents": "true",
                "orderBy": "startTime",
                "maxResults": "100",
            }
            path = urllib.parse.quote(calendar_id or "primary", safe="")
            url = f"{GOOGLE_API}/calendars/{path}/events?{urllib.parse.urlencode(query)}"
            return url, {}
        query = {
            "startDateTime": lo.strftime(stamp),
            "endDateTime": hi.strftime(stamp),
            "$select": "subject,start,end,location,isAllDay,isCancelled,responseStatus",
            "$top": "100",
        }
        path = f"/calendars/{urllib.parse.quote(calendar_id, safe='')}" if calendar_id else ""
        url = f"{GRAPH_API}/me{path}/calendarView?{urllib.parse.urlencode(query)}"
        return url, {"Prefer": 'outlook.timezone="UTC"'}

    def _calendar_events(
        self, row: sqlite3.Row, calendar_id: str, day: date, tz: tzinfo
    ) -> tuple[list[Event], bool]:
        """(a day's events of one calendar, whether that is all of them). A page may be short or
        empty with more to come, so only a missing next page ends the day. Too many pages, or a
        next link that isn't Graph's, leave it partly read."""
        provider = row["kind"]
        reader = google_events if provider == GOOGLE else graph_events
        first, headers = self._events_request(provider, calendar_id, day, tz)
        url = first
        events: list[Event] = []
        for _ in range(MAX_EVENT_PAGES):
            answer = self._api_get(provider, row["id"], url, headers)
            events.extend(reader(answer, day, tz))
            more = answer if isinstance(answer, dict) else {}
            if provider == GOOGLE:
                if not (page := more.get("nextPageToken")):
                    return events, True
                url = f"{first}&{urllib.parse.urlencode({'pageToken': str(page)})}"
            else:
                if not (link := more.get("@odata.nextLink")):
                    return events, True
                url = str(link)
                if not url.startswith(f"{GRAPH_API}/"):  # only Graph may see the token
                    log.info("A next page of %s events was refused: not a Graph link", provider)
                    return events, False
        log.info("One %s calendar has more than %d pages of events", provider, MAX_EVENT_PAGES)
        return events, False

    def _oauth_events(
        self, row: sqlite3.Row, day: date, tz: tzinfo
    ) -> tuple[list[Event], list[str], list[str]]:
        """(the day's events of an account's chosen calendars, what couldn't be read, the names
        of those only partly read; the main calendar's is empty until calendars are chosen). One
        calendar that can't be read costs only its own events, but after a network failure the
        rest aren't tried, so a dead network costs one timeout. Anything wrong with the whole
        account raises, and so does reading none of its calendars."""
        provider = row["kind"]
        calendars = self._open_chosen(row) or [AccountCalendar("", "", True)]
        events: list[Event] = []
        failed: list[str] = []
        partial: list[str] = []
        problem: FetchError | ApiStatusError | None = None  # the first one
        for i, calendar in enumerate(calendars):
            try:
                found, complete = self._calendar_events(row, calendar.id, day, tz)
            except FetchError as e:
                if not calendar.id:
                    raise
                problem = problem or e
                log.info("Chosen %s calendars skipped: %s", provider, type(e).__name__)
                failed.append(f"{calendar.name} ({_safe_message(e, row['host'])})")
                failed.extend(f"{c.name} (not tried)" for c in calendars[i + 1 :])
                break
            except ApiStatusError as e:
                if not calendar.id:
                    raise
                problem = problem or e
                log.info("One chosen %s calendar skipped: HTTP %s", provider, e.status)
                failed.append(f"{calendar.name} (HTTP {e.status})")
                continue
            events.extend(found)
            if not complete:
                partial.append(calendar.name)
        if problem and len(failed) == len(calendars):
            raise problem
        return events, failed, partial

    def remove(self, source_id: str) -> CalendarSource:
        """Delete a source and its secrets so nothing more is imported from it. A Google
        connection's token is also revoked (best effort), unless another connection uses, or may
        use, the same account: Google would end that one too."""
        account = ""  # unknown
        if self.get(source_id).kind == GOOGLE and self._google_ids(besides=source_id):
            try:
                account = self._google_account(source_id)  # asked while its token is still here
            except (OAuthError, CalendarNotFoundError, ValueError):
                pass  # it is removed all the same
        conn = self._connect()
        try:
            row = self._row(conn, source_id)
            view = self._view(row)
            secret_text = ""
            if row["kind"] == GOOGLE:
                try:
                    secret_text = self._open(row)
                except SecretError:
                    secret_text = ""
            conn.execute(
                "DELETE FROM calendar_sources WHERE id = ? AND owner = ?", (source_id, self.owner)
            )
            conn.commit()
        finally:
            conn.close()
        if secret_text:
            if self._google_account_in_use(account):
                log.info("Google token not revoked: another connection may use its account")
            else:
                self._revoke_google(secret_text)
        log.info("Calendar source removed (%s)", view.kind)
        return view

    def _google_ids(self, besides: str = "") -> list[str]:
        return [s.id for s in self.sources() if s.kind == GOOGLE and s.id != besides]

    def _google_account(self, source_id: str) -> str:
        """The ID of a Google connection's main calendar, which is the same for every connection
        to that account; empty when Google doesn't say. It is private: never log it."""
        return next((c.id for c in self.list_calendars(source_id) if c.main), "")

    def _google_account_in_use(self, account: str) -> bool:
        """Whether revoking a removed connection to `account` (empty = unknown) could end one of
        the remaining Google connections. When in doubt, it could."""
        for source_id in self._google_ids():
            if not account:
                return True
            try:
                other = self._google_account(source_id)
            except (ConnectionEndedError, CalendarNotFoundError):
                continue  # nothing left to end
            except (OAuthError, ValueError):
                return True
            if other in ("", account):
                return True
        return False

    def _revoke_google(self, secret_text: str) -> None:
        try:
            tokens = json.loads(secret_text)
            token = tokens.get("refresh_token") or tokens.get("access_token") or ""
        except (ValueError, AttributeError):
            return
        if not token:
            return
        spec = provider_spec(GOOGLE)
        with self.redactor.protect(token):
            try:
                status, _ = self.transport(
                    spec.revoke_url,
                    method="POST",
                    data=urllib.parse.urlencode({"token": token}).encode("ascii"),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                if status != 200:
                    log.info("Google token revoke answered HTTP %s", status)
            except FetchError as e:
                log.info("Google token revoke failed: %s", type(e).__name__)

    def _name(self, row: sqlite3.Row) -> str:
        """A source's name for a note, with an account learned since `row` was read."""
        try:
            return self.get(row["id"]).name
        except CalendarNotFoundError:  # removed meanwhile
            return self._view(row).name

    # ---- a day's events ------------------------------------------------------------------------

    def day_events(self, day: date, tz: tzinfo) -> DayEvents:
        """Every source's events overlapping `day` in `tz`, cleaned, without repeats. A source
        that fails is left out with a note naming it (never its link)."""
        result = DayEvents()
        if not self.store.db_path.is_file():
            return result
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM calendar_sources WHERE owner = ? ORDER BY created, id",
                (self.owner,),
            ).fetchall()
        finally:
            conn.close()
        found: list[Event] = []
        for row in rows:
            kind, host = row["kind"], row["host"]
            failed: list[str] = []
            partial: list[str] = []
            try:
                if kind == ICS_URL:
                    url = self._open(row)
                    with self.redactor.protect(url):
                        events = parse_events(self._download(url), day, day + timedelta(days=1), tz)
                elif kind == ICS_FILE:
                    events = parse_events(self._open(row), day, day + timedelta(days=1), tz)
                elif kind in (GOOGLE, MICROSOFT):
                    events, failed, partial = self._oauth_events(row, day, tz)
                    if not row["account"]:
                        self._learn_account(row["id"])
                else:
                    continue
            except (
                FetchError,
                CalendarError,
                CalendarNotFoundError,
                OAuthError,
                SecretError,
                ValueError,
            ) as e:
                log.info("Calendar %s (%s) skipped: %s", kind, host or "file", type(e).__name__)
                message = _safe_message(e, host)
                self._record(row["id"], "error", message)
                result.notes.append(
                    f"{self._name(row)} couldn't be read ({message}), so it was left out."
                )
                continue
            if failed or partial:
                name = self._name(row)
                messages = []
                if failed:
                    messages.append(f"Couldn't read {len(failed)} of the chosen calendars.")
                    result.notes.append(
                        f"{name}: couldn't read {', '.join(failed)}; the rest was used."
                    )
                if partial:
                    messages.append("Only part of the day's events could be read.")
                    which = ", ".join(filter(None, partial))
                    was = f": only partly read {which}" if which else " was only partly read"
                    result.notes.append(f"{name}{was}, so some events may be missing.")
                # Calendar names stay out of the message, which isn't encrypted.
                self._record(row["id"], "error", " ".join(messages))
            elif row["status"] != "ok":
                self._record(row["id"], "ok", "Read for a pick.")
            found.extend(clean_event(e) for e in events)
        result.events = sorted(_dedupe(found), key=_sort_key)[:MAX_EVENTS]
        return result


def _word(text: object) -> str:
    """A provider's error code, reduced to something safe to log."""
    return re.sub(r"[^A-Za-z0-9_.-]", "", str(text or ""))[:40]


def _safe_message(error: Exception, host: str) -> str:
    """What went wrong, without the link: FetchError and OAuthError messages name only hosts;
    anything else is described by its kind."""
    if isinstance(error, FetchError | OAuthError):
        return str(error).rstrip(".")
    if isinstance(error, CalendarError):
        return "not a calendar the reader understands"
    if isinstance(error, SecretError):
        return "saved with a different APP_SECRET_KEY; remove it and add it again"
    return f"{type(error).__name__} from {host or 'the file'}"


class Calendars:
    """Builds each user's `UserCalendars` with the app's OAuth clients, network transport and
    log redactor."""

    def __init__(
        self,
        clients: Iterable[OAuthClient] = (),
        *,
        transport: Transport | None = None,
        redactor: SecretRedactingFilter | None = None,
    ):
        self.clients = {c.provider: c for c in clients}
        self.transport = transport
        self.redactor = redactor

    def configured(self, provider: str) -> bool:
        return provider in self.clients

    def for_user(self, store: UserStorage, *, transport: Transport | None = None) -> UserCalendars:
        return UserCalendars(
            store,
            self.clients,
            transport=transport or self.transport,
            redactor=self.redactor,
        )

"""Cloudflare Access verification for `outfit web`: the one gate in front of every route.

Cloudflare Access signs in the user and forwards a JWT in `Cf-Access-Jwt-Assertion`. Each
request is checked here before any page, form, static file, health check or callback runs:
RS256 signature against the team's `/cdn-cgi/access/certs` keys, exact issuer, expected
audience, `exp`/`nbf`/`iat` with at most 60 seconds of skew, then the email allowlist (or, for
email-less service tokens, the `common_name` allowlist). Anything else gets the same bare 403.

Cookies and headers that merely claim an email (`Cf-Access-Authenticated-User-Email`, ...) are
never trusted. Failures are logged by category only; tokens never reach the log.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import jwt
from starlette.concurrency import run_in_threadpool

from . import http
from .theme import PLAIN_CSS

log = logging.getLogger("outfit_agent.access")

JWT_HEADER = "cf-access-jwt-assertion"
CERTS_PATH = "/cdn-cgi/access/certs"
LOGOUT_PATH = "/cdn-cgi/access/logout"
ALGORITHM = "RS256"
LEEWAY_SECONDS = 60
KEYS_TTL_SECONDS = 3600
REFRESH_INTERVAL_SECONDS = 60
MAX_TOKEN_LENGTH = 16 * 1024
MAX_JWKS_BYTES = 1024 * 1024
FETCH_TIMEOUT = 5

FORBIDDEN_HTML = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    f"<title>Forbidden</title><style>{PLAIN_CSS}</style></head><body><h1>Forbidden</h1>"
    "<p>You don't have access to this page.</p></body></html>"
).encode()


class AccessDenied(Exception):  # noqa: N818 - a refusal, not a bug
    """A request without a valid, allowlisted Access identity. `category` is safe to log."""

    def __init__(self, category: str):
        super().__init__(category)
        self.category = category


@dataclass(frozen=True)
class Identity:
    """Who a request is from, after verification. Only this object goes downstream."""

    kind: str  # "user", "service" or "dev"
    email: str = ""  # lower-cased; empty for service tokens
    service: str = ""  # the service token's common_name

    @property
    def is_user(self) -> bool:
        return bool(self.email)

    @property
    def key(self) -> str:
        """A stable string naming this identity, e.g. to bind CSRF tokens to it."""
        return f"user:{self.email}" if self.email else f"service:{self.service}"

    @property
    def label(self) -> str:
        return self.email or self.service


def split_list(text: str | None) -> list[str]:
    """Entries separated by commas, semicolons or whitespace."""
    return [p for p in re.split(r"[\s,;]+", text or "") if p]


def normalize(value: str) -> str:
    return value.strip().casefold()


def team_issuer(team_domain: str) -> str:
    """`https://<team>.cloudflareaccess.com` from the team domain as an operator may write it:
    with or without `https://`, a trailing slash, or just the team name."""
    text = (team_domain or "").strip().rstrip("/")
    if not text:
        raise ValueError("the team domain is empty")
    if "://" not in text:
        if "." not in text:
            text = f"{text}.cloudflareaccess.com"
        text = f"https://{text}"
    parts = urlsplit(text)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("the team domain must be an https:// address")
    if parts.path or parts.query or parts.fragment or parts.username or parts.password:
        raise ValueError("the team domain must be a bare host such as <team>.cloudflareaccess.com")
    return f"https://{parts.netloc.lower()}"


@dataclass(frozen=True)
class AccessSettings:
    issuer: str  # exact `iss`, also the base for certs and logout
    audience: str
    allowed_emails: frozenset[str]
    allowed_services: frozenset[str] = frozenset()

    @classmethod
    def build(
        cls,
        team_domain: str,
        audience: str,
        emails: Iterable[str],
        services: Iterable[str] = (),
    ) -> AccessSettings:
        return cls(
            issuer=team_issuer(team_domain),
            audience=audience.strip(),
            allowed_emails=frozenset(normalize(e) for e in emails if e.strip()),
            allowed_services=frozenset(normalize(s) for s in services if s.strip()),
        )

    @property
    def certs_url(self) -> str:
        return f"{self.issuer}{CERTS_PATH}"

    @property
    def logout_url(self) -> str:
        return f"{self.issuer}{LOGOUT_PATH}"


def fetch_json(url: str) -> Any:
    body = http.request(
        url, headers={"Accept": "application/json"}, retries=1, timeout=FETCH_TIMEOUT
    )
    if len(body) > MAX_JWKS_BYTES:
        raise ValueError("signing key set is too large")
    return json.loads(body)


def parse_jwks(doc: Any) -> dict[str, jwt.PyJWK]:
    """RS256 signing keys by `kid` from a JWKS document; other keys are skipped."""
    keys: dict[str, jwt.PyJWK] = {}
    entries = doc.get("keys") if isinstance(doc, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or entry.get("kty") != "RSA":
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid:
            continue
        if entry.get("alg", ALGORITHM) != ALGORITHM or entry.get("use", "sig") != "sig":
            continue
        try:
            keys[kid] = jwt.PyJWK(entry, algorithm=ALGORITHM)
        except jwt.PyJWTError:
            continue
    return keys


class SigningKeys:
    """The team's public keys, cached for an hour.

    A token signed with an unknown `kid` (Cloudflare rotated keys) refetches the set at once,
    but such refreshes happen at most once a minute, so a flood of made-up `kid`s can't turn
    into a flood of requests to Cloudflare. A failed fetch is retried no sooner either."""

    def __init__(
        self,
        url: str,
        fetch: Callable[[str], Any] = fetch_json,
        clock: Callable[[], float] = time.monotonic,
        ttl: float = KEYS_TTL_SECONDS,
        refresh_interval: float = REFRESH_INTERVAL_SECONDS,
    ):
        self.url = url
        self._fetch = fetch
        self._clock = clock
        self._ttl = ttl
        self._interval = refresh_interval
        self._lock = threading.Lock()
        self._keys: dict[str, jwt.PyJWK] = {}
        self._loaded_at: float | None = None  # last successful fetch
        self._failed_at: float | None = None  # last failed fetch
        self._forced_at: float | None = None  # last refresh for an unknown kid

    def get(self, kid: str) -> jwt.PyJWK | None:
        with self._lock:
            now = self._clock()
            fetched = False
            if self._loaded_at is None or now - self._loaded_at >= self._ttl:
                if self._may_retry(now):
                    self._load(now)
                    fetched = True
                elif self._loaded_at is not None:
                    self._keys = {}  # expired and Cloudflare is unreachable: fail closed
            key = self._keys.get(kid)
            if key is None and not fetched and self._may_retry(now):
                if self._forced_at is None or now - self._forced_at >= self._interval:
                    self._forced_at = now
                    self._load(now)
                    key = self._keys.get(kid)
            return key

    def _may_retry(self, now: float) -> bool:
        return self._failed_at is None or now - self._failed_at >= self._interval

    def _load(self, now: float) -> None:
        try:
            keys = parse_jwks(self._fetch(self.url))
        except Exception as e:  # network, HTTP or JSON trouble: log the kind only
            self._failed_at = now
            if self._loaded_at is not None and now - self._loaded_at >= self._ttl:
                self._keys = {}
            log.warning("Access signing keys could not be fetched (%s)", type(e).__name__)
            return
        if not keys:
            self._failed_at = now
            log.warning("Access signing key set had no RS256 keys")
            return
        self._keys = keys
        self._loaded_at = now
        self._failed_at = None


_DECODE_ERRORS: tuple[tuple[type[Exception], str], ...] = (
    (jwt.ExpiredSignatureError, "expired"),
    (jwt.ImmatureSignatureError, "not_yet_valid"),
    (jwt.InvalidAudienceError, "bad_audience"),
    (jwt.InvalidIssuerError, "bad_issuer"),
    (jwt.InvalidSignatureError, "bad_signature"),
    (jwt.MissingRequiredClaimError, "missing_claim"),
    (jwt.InvalidAlgorithmError, "bad_algorithm"),
)


class AccessVerifier:
    """Turns a `Cf-Access-Jwt-Assertion` value into an allowlisted Identity, or refuses."""

    def __init__(self, settings: AccessSettings, keys: SigningKeys | None = None):
        self.settings = settings
        self.keys = keys or SigningKeys(settings.certs_url)

    def verify(self, token: str | None) -> Identity:
        token = (token or "").strip()
        if not token:
            raise AccessDenied("missing_token")
        if len(token) > MAX_TOKEN_LENGTH:
            raise AccessDenied("malformed_token")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise AccessDenied("malformed_token") from None
        if header.get("alg") != ALGORITHM:
            raise AccessDenied("bad_algorithm")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AccessDenied("missing_kid")
        key = self.keys.get(kid)
        if key is None:
            raise AccessDenied("unknown_kid")
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=[ALGORITHM],
                audience=self.settings.audience,
                issuer=self.settings.issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
        except jwt.PyJWTError as e:
            for kind, category in _DECODE_ERRORS:
                if isinstance(e, kind):
                    raise AccessDenied(category) from None
            raise AccessDenied("invalid_token") from None
        return self.identity(claims)

    def identity(self, claims: Mapping[str, Any]) -> Identity:
        email = claims.get("email")
        if isinstance(email, str) and email.strip():
            if normalize(email) not in self.settings.allowed_emails:
                raise AccessDenied("email_not_allowed")
            return Identity(kind="user", email=normalize(email))
        name = claims.get("common_name")
        if isinstance(name, str) and name.strip():
            if normalize(name) not in self.settings.allowed_services:
                raise AccessDenied("service_not_allowed")
            return Identity(kind="service", service=name.strip())
        raise AccessDenied("no_identity")


Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


async def send_forbidden(send: Send) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"text/html; charset=utf-8"),
                (b"content-length", str(len(FORBIDDEN_HTML)).encode()),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": FORBIDDEN_HTML})


def header_value(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or []:
        if key.lower() == name:
            return value.decode("latin-1")
    return None


class AccessGuard:
    """ASGI middleware wrapping the whole web app, so no route can be reached around it.

    With a `dev_identity` (only ever set from the environment at startup, in explicit
    development mode) every request is that identity and request input is ignored."""

    def __init__(
        self,
        app: ASGIApp,
        verifier: AccessVerifier | None = None,
        dev_identity: Identity | None = None,
    ):
        if verifier is None and dev_identity is None:
            raise ValueError("AccessGuard needs a verifier or a development identity")
        self.app = app
        self.verifier = verifier
        self.dev_identity = dev_identity

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope.get("type")
        if kind == "lifespan":
            await self.app(scope, receive, send)
            return
        if kind != "http":
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        try:
            identity = await self.authenticate(scope)
        except AccessDenied as e:
            log.warning(
                "Access denied (%s): %s %s", e.category, scope.get("method"), scope.get("path")
            )
            await send_forbidden(send)
            return
        state = scope.setdefault("state", {})
        state["identity"] = identity
        await self.app(scope, receive, send)

    async def authenticate(self, scope: Scope) -> Identity:
        if self.dev_identity is not None:
            return self.dev_identity
        assert self.verifier is not None
        token = header_value(scope, JWT_HEADER.encode())
        return await run_in_threadpool(self.verifier.verify, token)

"""Cloudflare Access JWT verification, JWKS caching, and fail-closed web startup config."""

from __future__ import annotations

import json
import os
import secrets
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jwt
from cryptography import x509

from . import http

JWKS_TTL_SECONDS = 3600.0
JWKS_REFRESH_COOLDOWN_SECONDS = 60.0
MAX_TIME_SKEW_SECONDS = 60


class AccessError(RuntimeError):
    """Startup configuration error when Access settings or secrets fail closed."""


class AuthRejected(Exception):
    """Access verification failed; carries only a safe failure category, never credentials."""

    def __init__(self, category: str):
        super().__init__(category)
        self.category = category


@dataclass(frozen=True)
class Identity:
    """Verified downstream request identity."""

    email: str = ""
    subject: str = ""
    common_name: str = ""
    is_service: bool = False
    is_dev: bool = False

    @property
    def display_name(self) -> str:
        return self.email or self.common_name or self.subject


@dataclass(frozen=True)
class WebConfig:
    """Validated startup settings for `outfit web`."""

    app_env: str
    host: str
    port: int
    data_dir: Path
    team_domain: str
    audiences: tuple[str, ...]
    allowed_emails: frozenset[str]
    allowed_service_tokens: frozenset[str]
    dev_auth_email: str
    secret_key: str
    is_dev: bool

    @property
    def jwks_url(self) -> str:
        return f"{self.team_domain}/cdn-cgi/access/certs"

    @property
    def logout_url(self) -> str:
        if self.team_domain:
            return f"{self.team_domain}/cdn-cgi/access/logout"
        return "/cdn-cgi/access/logout"


def normalize_team_domain(raw: str) -> str:
    value = raw.strip().rstrip("/")
    if not value:
        return ""
    if not value.startswith(("https://", "http://")):
        value = f"https://{value}"
    return value


def parse_allowed_emails(raw: str) -> frozenset[str]:
    return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())


def parse_allowed_service_tokens(raw: str) -> frozenset[str]:
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def _parse_port(raw: str) -> int:
    text = raw.strip()
    if not text:
        return 8000
    try:
        port = int(text)
    except ValueError as err:
        raise AccessError(f"APP_PORT must be a TCP port number, got {raw!r}") from err
    if not 1 <= port <= 65535:
        raise AccessError(f"APP_PORT must be between 1 and 65535, got {port}")
    return port


def load_web_config(
    root: Path,
    env: Mapping[str, str] | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
) -> WebConfig:
    """Load and validate fail-closed web startup configuration."""
    source = os.environ if env is None else env
    app_env = (source.get("APP_ENV") or "").strip().lower()
    is_dev = app_env == "development"

    resolved_host = (host or source.get("APP_HOST") or "127.0.0.1").strip()
    if not resolved_host:
        raise AccessError("APP_HOST must not be empty")
    resolved_port = (
        port
        if port is not None
        else _parse_port(source.get("APP_PORT") or source.get("PORT") or "")
    )
    if not 1 <= resolved_port <= 65535:
        raise AccessError(f"port must be between 1 and 65535, got {resolved_port}")

    raw_data = (source.get("OUTFIT_WEB_DATA") or "data/web").strip()
    data_path = Path(raw_data).expanduser()
    data_dir = data_path if data_path.is_absolute() else root / data_path

    team_domain = normalize_team_domain(source.get("CF_ACCESS_TEAM_DOMAIN") or "")
    audiences = tuple(
        item.strip() for item in (source.get("CF_ACCESS_AUD") or "").split(",") if item.strip()
    )
    allowed_emails = parse_allowed_emails(source.get("ALLOWED_EMAILS") or "")
    allowed_service_tokens = parse_allowed_service_tokens(
        source.get("ALLOWED_SERVICE_TOKENS") or ""
    )
    raw_dev_email = (source.get("DEV_AUTH_EMAIL") or "").strip().lower()
    secret_key = (
        source.get("APP_SECRET_KEY")
        or source.get("ENCRYPTION_KEY")
        or source.get("SECRET_KEY")
        or ""
    ).strip()

    if not is_dev:
        if raw_dev_email:
            raise AccessError(
                "DEV_AUTH_EMAIL is forbidden unless APP_ENV=development; refusing to start"
            )
        missing = []
        if not team_domain:
            missing.append("CF_ACCESS_TEAM_DOMAIN")
        if not audiences:
            missing.append("CF_ACCESS_AUD")
        if not allowed_emails:
            missing.append("ALLOWED_EMAILS")
        if not secret_key:
            missing.append("APP_SECRET_KEY")
        if missing:
            raise AccessError(
                f"Cannot start web server without {', '.join(missing)} when APP_ENV is "
                f"{app_env or 'unset'}"
            )
    else:
        if raw_dev_email:
            if "@" not in raw_dev_email or any(ch.isspace() for ch in raw_dev_email):
                raise AccessError("DEV_AUTH_EMAIL must be a valid email address")
            if not secret_key:
                secret_key = secrets.token_urlsafe(32)
        else:
            missing = []
            if not team_domain:
                missing.append("CF_ACCESS_TEAM_DOMAIN")
            if not audiences:
                missing.append("CF_ACCESS_AUD")
            if not allowed_emails:
                missing.append("ALLOWED_EMAILS")
            if not secret_key:
                missing.append("APP_SECRET_KEY")
            if missing:
                raise AccessError(
                    "In APP_ENV=development without DEV_AUTH_EMAIL, set " + ", ".join(missing)
                )

    return WebConfig(
        app_env=app_env or "production",
        host=resolved_host,
        port=resolved_port,
        data_dir=data_dir,
        team_domain=team_domain,
        audiences=audiences,
        allowed_emails=allowed_emails,
        allowed_service_tokens=allowed_service_tokens,
        dev_auth_email=raw_dev_email if is_dev else "",
        secret_key=secret_key,
        is_dev=is_dev,
    )


def _fetch_jwks(url: str) -> dict[str, Any]:
    raw = http.request(url, headers={"Accept": "application/json"}, retries=1, timeout=5)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as err:
        raise http.FetchError("JWKS endpoint returned invalid JSON") from err
    if not isinstance(parsed, dict):
        raise http.FetchError("JWKS payload must be a JSON object")
    return parsed


def _parse_jwks_keys(bundle: Mapping[str, Any]) -> dict[str, Any]:
    keys: dict[str, Any] = {}
    for entry in bundle.get("keys") or ():
        if not isinstance(entry, Mapping):
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid:
            continue
        if entry.get("kty") != "RSA":
            continue
        try:
            keys[kid] = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(dict(entry)))
        except (jwt.PyJWTError, ValueError, TypeError):
            continue

    for entry in bundle.get("public_certs") or ():
        if not isinstance(entry, Mapping):
            continue
        kid = entry.get("kid")
        cert_pem = entry.get("cert")
        if isinstance(kid, str) and kid and kid not in keys and isinstance(cert_pem, str):
            try:
                cert = x509.load_pem_x509_certificate(cert_pem.encode("utf-8"))
                keys[kid] = cert.public_key()
            except ValueError:
                continue
    return keys


class JWKSCache:
    """Thread-safe 1-hour JWKS cache with 1-minute cooldown on unknown-kid refresh."""

    def __init__(
        self,
        jwks_url: str,
        *,
        fetcher: Callable[[str], dict[str, Any]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        ttl_seconds: float = JWKS_TTL_SECONDS,
        refresh_cooldown_seconds: float = JWKS_REFRESH_COOLDOWN_SECONDS,
    ):
        self.jwks_url = jwks_url
        self._fetcher = fetcher or _fetch_jwks
        self._clock = clock
        self._ttl_seconds = ttl_seconds
        self._refresh_cooldown_seconds = refresh_cooldown_seconds
        self._lock = threading.Lock()
        self._keys: dict[str, Any] = {}
        self._last_fetched: float | None = None
        self._last_unknown_refresh: float | None = None

    def get_key(self, kid: str) -> Any:
        with self._lock:
            now = self._clock()
            expired = self._last_fetched is None or (now - self._last_fetched) >= self._ttl_seconds
            fetched_now = False
            if expired:
                self._refresh_locked(now)
                fetched_now = True

            if kid in self._keys:
                return self._keys[kid]

            if fetched_now:
                raise AuthRejected("unknown_kid")

            if (
                self._last_unknown_refresh is not None
                and (now - self._last_unknown_refresh) < self._refresh_cooldown_seconds
            ):
                raise AuthRejected("jwks_refresh_rate_limited")

            self._last_unknown_refresh = now
            self._refresh_locked(now)
            if kid in self._keys:
                return self._keys[kid]
            raise AuthRejected("unknown_kid")

    def _refresh_locked(self, now: float) -> None:
        try:
            bundle = self._fetcher(self.jwks_url)
        except Exception as err:
            raise AuthRejected("jwks_fetch_failed") from err
        keys = _parse_jwks_keys(bundle)
        if not keys:
            raise AuthRejected("jwks_empty")
        self._keys = keys
        self._last_fetched = now


def _header_value(headers: Mapping[str, str], target: str) -> str:
    lowered = target.lower()
    for name, value in headers.items():
        if name.lower() == lowered:
            return value
    return ""


class AccessVerifier:
    """Single shared Cloudflare Access verification layer for every web route."""

    def __init__(
        self,
        config: WebConfig,
        *,
        jwks_cache: JWKSCache | None = None,
        log_fn: Callable[[str], None] | None = None,
    ):
        self.config = config
        self.jwks_cache = jwks_cache or (JWKSCache(config.jwks_url) if config.team_domain else None)
        self._log_fn = log_fn or (lambda msg: print(msg, file=sys.stderr, flush=True))

    def log_failure(self, category: str) -> None:
        self._log_fn(f"outfit web: auth_failure category={category}")

    def verify(self, headers: Mapping[str, str]) -> Identity:
        if self.config.is_dev and self.config.dev_auth_email:
            # Always return the startup-configured dev identity; ignore request headers/query.
            return Identity(
                email=self.config.dev_auth_email,
                subject=self.config.dev_auth_email,
                is_dev=True,
            )

        token = _header_value(headers, "Cf-Access-Jwt-Assertion").strip()
        if not token:
            raise AuthRejected("missing_token")

        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as err:
            raise AuthRejected("invalid_header") from err

        if header.get("alg") != "RS256":
            raise AuthRejected("disallowed_alg")

        kid = header.get("kid")
        if not isinstance(kid, str) or not kid.strip():
            raise AuthRejected("missing_kid")

        assert self.jwks_cache is not None
        public_key = self.jwks_cache.get_key(kid)

        try:
            payload = jwt.decode(
                token,
                key=public_key,
                algorithms=["RS256"],
                audience=list(self.config.audiences),
                issuer=self.config.team_domain,
                leeway=MAX_TIME_SKEW_SECONDS,
                options={
                    "require": ["exp", "iat", "iss", "aud"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_iat": True,
                    "verify_aud": True,
                    "verify_iss": True,
                },
            )
        except jwt.ExpiredSignatureError as err:
            raise AuthRejected("expired_token") from err
        except jwt.ImmatureSignatureError as err:
            raise AuthRejected("immature_token") from err
        except jwt.InvalidAudienceError as err:
            raise AuthRejected("invalid_audience") from err
        except jwt.InvalidIssuerError as err:
            raise AuthRejected("invalid_issuer") from err
        except jwt.InvalidSignatureError as err:
            raise AuthRejected("invalid_signature") from err
        except jwt.MissingRequiredClaimError as err:
            raise AuthRejected("missing_claim") from err
        except jwt.PyJWTError as err:
            raise AuthRejected("invalid_token") from err

        return self._authorize_claims(payload)

    def _authorize_claims(self, payload: Mapping[str, Any]) -> Identity:
        raw_email = payload.get("email")
        if raw_email is not None and raw_email != "":
            if not isinstance(raw_email, str):
                raise AuthRejected("invalid_email_claim")
            email = raw_email.strip().lower()
            if not email:
                raise AuthRejected("invalid_email_claim")
            if email not in self.config.allowed_emails:
                raise AuthRejected("unlisted_email")
            sub = payload.get("sub")
            subject = sub.strip() if isinstance(sub, str) and sub.strip() else email
            return Identity(email=email, subject=subject, is_service=False, is_dev=False)

        raw_cn = payload.get("common_name")
        if isinstance(raw_cn, str) and raw_cn.strip():
            common_name = raw_cn.strip()
            if common_name not in self.config.allowed_service_tokens:
                raise AuthRejected("unlisted_service_token")
            return Identity(
                email="",
                subject=common_name,
                common_name=common_name,
                is_service=True,
                is_dev=False,
            )

        raise AuthRejected("missing_identity")

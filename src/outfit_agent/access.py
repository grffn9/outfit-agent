"""Cloudflare Access JWT verification, JWKS caching, and fail-closed startup configuration."""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import jwt
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import rsa

from . import http

ACCESS_HEADER = "Cf-Access-Jwt-Assertion"
JWKS_TTL_SECONDS = 3600.0
JWKS_REFRESH_COOLDOWN_SECONDS = 60.0
JWT_SKEW_SECONDS = 60
ALLOWED_ALGORITHMS = ["RS256"]


class StartupConfigError(ValueError):
    """Raised when required Access or encryption startup settings are missing or unsafe."""


class AccessError(RuntimeError):
    """Authentication or authorization failure carrying a safe log category only."""

    def __init__(self, category: str):
        super().__init__(category)
        self.category = category


@dataclass(frozen=True)
class AccessIdentity:
    """Verified caller identity extracted from a validated Access assertion or dev config."""

    subject: str
    email: str = ""
    common_name: str = ""
    sub: str = ""
    is_service_token: bool = False
    auth_method: str = "access_jwt"

    @property
    def display_name(self) -> str:
        return self.email or self.common_name or self.subject


@dataclass(frozen=True)
class AccessConfig:
    """Validated startup configuration for the web server and Access verifier."""

    app_env: str
    is_dev: bool
    team_domain: str
    aud: str
    allowed_emails: frozenset[str]
    allowed_service_tokens: frozenset[str]
    secret_key: str = ""
    dev_auth_email: str = ""
    host: str = "127.0.0.1"
    port: int = 8000
    web_data: Path = Path("data/web")
    startup_warnings: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return (
            f"AccessConfig(app_env={self.app_env!r}, is_dev={self.is_dev!r}, "
            f"team_domain={self.team_domain!r}, host={self.host!r}, port={self.port!r})"
        )

    @property
    def certs_url(self) -> str:
        return f"{self.team_domain}/cdn-cgi/access/certs"

    @property
    def logout_url(self) -> str:
        if self.team_domain:
            return f"{self.team_domain}/cdn-cgi/access/logout"
        return "/cdn-cgi/access/logout"


def _normalize_team_domain(raw: str) -> str:
    text = raw.strip().rstrip("/")
    if not text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    parsed = urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise StartupConfigError("CF_ACCESS_TEAM_DOMAIN must be a valid http(s) domain URL")
    return f"{parsed.scheme}://{parsed.netloc}"


def _parse_csv(raw: str, *, lower: bool = False) -> frozenset[str]:
    items = []
    for entry in raw.split(","):
        cleaned = entry.strip()
        if lower:
            cleaned = cleaned.lower()
        if cleaned:
            items.append(cleaned)
    return frozenset(items)


def _parse_port(raw: str | None) -> int:
    text = (raw or "").strip()
    if not text:
        return 8000
    try:
        port = int(text)
    except ValueError as err:
        raise StartupConfigError(f"APP_PORT must be an integer, got {text!r}") from err
    if not 0 <= port <= 65535:
        raise StartupConfigError(f"APP_PORT must be between 0 and 65535, got {port}")
    return port


def _validate_email(email: str, label: str) -> str:
    cleaned = email.strip().lower()
    if not cleaned or "@" not in cleaned or any(ch.isspace() for ch in cleaned):
        raise StartupConfigError(f"{label} must be a valid email address")
    local, _, domain = cleaned.partition("@")
    if not local or not domain or "." not in domain:
        raise StartupConfigError(f"{label} must be a valid email address")
    return cleaned


def load_access_config(
    env: Mapping[str, str] | None = None,
    *,
    root: Path | None = None,
    host: str | None = None,
    port: int | None = None,
) -> AccessConfig:
    """Validate startup environment for `outfit web`, failing closed in production."""
    raw_env = os.environ if env is None else env
    base_root = root or Path.cwd()

    raw_app_env = (raw_env.get("APP_ENV") or "").strip().lower()
    is_dev = raw_app_env == "development"
    app_env = "development" if is_dev else (raw_app_env or "production")

    raw_dev_email = (raw_env.get("DEV_AUTH_EMAIL") or "").strip()
    if raw_dev_email and not is_dev:
        raise StartupConfigError(
            "DEV_AUTH_EMAIL is only permitted when APP_ENV=development; refusing unsafe startup"
        )

    secret_key = (raw_env.get("APP_SECRET_KEY") or "").strip()
    if not is_dev and not secret_key:
        raise StartupConfigError("APP_SECRET_KEY is required when APP_ENV is production or unset")

    warnings: list[str] = []
    dev_auth_email = ""
    team_domain = _normalize_team_domain(raw_env.get("CF_ACCESS_TEAM_DOMAIN") or "")
    aud = (raw_env.get("CF_ACCESS_AUD") or "").strip()
    allowed_emails = _parse_csv(raw_env.get("ALLOWED_EMAILS") or "", lower=True)
    allowed_service_tokens = _parse_csv(raw_env.get("ALLOWED_SERVICE_TOKENS") or "", lower=False)

    if is_dev and raw_dev_email:
        dev_auth_email = _validate_email(raw_dev_email, "DEV_AUTH_EMAIL")
        warnings.append(
            "WARNING: APP_ENV=development with DEV_AUTH_EMAIL active; "
            "Cloudflare Access JWT verification is bypassed for local development."
        )
        if not secret_key:
            secret_key = secrets.token_urlsafe(32)
            warnings.append(
                "WARNING: APP_SECRET_KEY is unset in development mode; "
                "using an ephemeral process secret."
            )
    else:
        if is_dev and not secret_key:
            secret_key = secrets.token_urlsafe(32)
            warnings.append(
                "WARNING: APP_SECRET_KEY is unset in development mode; "
                "using an ephemeral process secret."
            )
        missing: list[str] = []
        if not team_domain:
            missing.append("CF_ACCESS_TEAM_DOMAIN")
        if not aud:
            missing.append("CF_ACCESS_AUD")
        if not allowed_emails:
            missing.append("ALLOWED_EMAILS")
        if missing:
            raise StartupConfigError(
                "Missing required Cloudflare Access configuration: " + ", ".join(missing)
            )

    resolved_host = (host if host is not None else (raw_env.get("APP_HOST") or "")).strip()
    if not resolved_host:
        resolved_host = "127.0.0.1"
    resolved_port = (
        port if port is not None else _parse_port(raw_env.get("APP_PORT") or raw_env.get("PORT"))
    )
    if not 0 <= resolved_port <= 65535:
        raise StartupConfigError(f"Port must be between 0 and 65535, got {resolved_port}")

    raw_web_data = (raw_env.get("OUTFIT_WEB_DATA") or "data/web").strip()
    web_data = Path(raw_web_data).expanduser()
    if not web_data.is_absolute():
        web_data = base_root / web_data

    return AccessConfig(
        app_env=app_env,
        is_dev=is_dev,
        team_domain=team_domain,
        aud=aud,
        allowed_emails=allowed_emails,
        allowed_service_tokens=allowed_service_tokens,
        secret_key=secret_key,
        dev_auth_email=dev_auth_email,
        host=resolved_host,
        port=resolved_port,
        web_data=web_data,
        startup_warnings=tuple(warnings),
    )


def _header_ci(headers: Mapping[str, str], target: str) -> str:
    lowered = target.lower()
    for name, value in headers.items():
        if name.lower() == lowered:
            return value
    return ""


def _parse_jwks_payload(payload: Any) -> dict[str, rsa.RSAPublicKey]:
    if not isinstance(payload, dict):
        raise AccessError("jwks_invalid")
    keys_out: dict[str, rsa.RSAPublicKey] = {}

    raw_keys = payload.get("keys")
    if isinstance(raw_keys, list):
        for entry in raw_keys:
            if not isinstance(entry, dict):
                continue
            kid = entry.get("kid")
            if not isinstance(kid, str) or not kid.strip():
                continue
            if entry.get("kty") != "RSA":
                continue
            alg = entry.get("alg")
            if alg is not None and alg != "RS256":
                continue
            use = entry.get("use")
            if use is not None and use != "sig":
                continue
            try:
                jwk = jwt.PyJWK.from_dict(entry, algorithm="RS256")
            except jwt.PyJWTError:
                continue
            if isinstance(jwk.key, rsa.RSAPublicKey):
                keys_out[kid.strip()] = jwk.key

    raw_certs: list[Any] = []
    if isinstance(payload.get("public_certs"), list):
        raw_certs.extend(payload["public_certs"])
    if isinstance(payload.get("public_cert"), dict):
        raw_certs.append(payload["public_cert"])
    for cert_entry in raw_certs:
        if not isinstance(cert_entry, dict):
            continue
        kid = cert_entry.get("kid")
        pem = cert_entry.get("cert")
        if not isinstance(kid, str) or not kid.strip() or not isinstance(pem, str):
            continue
        kid = kid.strip()
        if kid in keys_out:
            continue
        try:
            cert = x509.load_pem_x509_certificate(pem.encode("ascii"))
            pub = cert.public_key()
        except Exception:
            continue
        if isinstance(pub, rsa.RSAPublicKey):
            keys_out[kid] = pub

    return keys_out


class JwksCache:
    """In-memory Cloudflare Access JWKS cache with 1h TTL and 1/min unknown-kid refresh limit."""

    def __init__(
        self,
        certs_url: str,
        *,
        fetch_json: Callable[[str], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        ttl_seconds: float = JWKS_TTL_SECONDS,
        refresh_cooldown_seconds: float = JWKS_REFRESH_COOLDOWN_SECONDS,
    ):
        self.certs_url = certs_url
        self._fetch_json = fetch_json or (lambda url: http.get_json(url, retries=1, timeout=5))
        self._clock = clock
        self._ttl_seconds = ttl_seconds
        self._refresh_cooldown_seconds = refresh_cooldown_seconds
        self._lock = threading.Lock()
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._fetched_at: float | None = None
        self._last_forced_refresh_at: float | None = None

    def _refresh_locked(self) -> None:
        try:
            payload = self._fetch_json(self.certs_url)
        except AccessError:
            raise
        except Exception:
            raise AccessError("jwks_fetch_failed") from None
        parsed = _parse_jwks_payload(payload)
        self._keys = parsed
        self._fetched_at = self._clock()

    def get_key(self, kid: str) -> rsa.RSAPublicKey:
        with self._lock:
            now = self._clock()
            cache_fresh = (
                self._fetched_at is not None and (now - self._fetched_at) < self._ttl_seconds
            )
            if cache_fresh:
                key = self._keys.get(kid)
                if key is not None:
                    return key
                if (
                    self._last_forced_refresh_at is not None
                    and (now - self._last_forced_refresh_at) < self._refresh_cooldown_seconds
                ):
                    raise AccessError("jwks_rate_limited")
                self._last_forced_refresh_at = now
                self._refresh_locked()
            else:
                self._refresh_locked()

            key = self._keys.get(kid)
            if key is None:
                raise AccessError("unknown_kid")
            return key


class AccessVerifier:
    """Shared Cloudflare Access verification layer protecting all web routes."""

    def __init__(
        self,
        config: AccessConfig,
        *,
        fetch_json: Callable[[str], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.jwks = (
            JwksCache(config.certs_url, fetch_json=fetch_json, clock=clock)
            if config.team_domain
            else None
        )

    def verify(self, headers: Mapping[str, str]) -> AccessIdentity:
        """Return verified identity or raise AccessError with a credential-free category."""
        if self.config.is_dev and self.config.dev_auth_email:
            return AccessIdentity(
                subject=self.config.dev_auth_email,
                email=self.config.dev_auth_email,
                auth_method="dev",
            )

        token = _header_ci(headers, ACCESS_HEADER).strip()
        if not token:
            raise AccessError("missing_assertion")

        try:
            unverified = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise AccessError("malformed_token") from None

        if unverified.get("alg") != "RS256":
            raise AccessError("invalid_algorithm")

        kid = unverified.get("kid")
        if not isinstance(kid, str) or not kid.strip():
            raise AccessError("missing_kid")

        if self.jwks is None:
            raise AccessError("jwks_unconfigured")
        key = self.jwks.get_key(kid.strip())

        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=ALLOWED_ALGORITHMS,
                audience=self.config.aud,
                issuer=self.config.team_domain,
                leeway=JWT_SKEW_SECONDS,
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
        except jwt.ExpiredSignatureError:
            raise AccessError("expired_token") from None
        except jwt.ImmatureSignatureError:
            raise AccessError("immature_token") from None
        except jwt.InvalidIssuerError:
            raise AccessError("invalid_issuer") from None
        except jwt.InvalidAudienceError:
            raise AccessError("invalid_audience") from None
        except jwt.InvalidSignatureError:
            raise AccessError("invalid_signature") from None
        except jwt.InvalidAlgorithmError:
            raise AccessError("invalid_algorithm") from None
        except jwt.MissingRequiredClaimError:
            raise AccessError("missing_claim") from None
        except jwt.PyJWTError:
            raise AccessError("invalid_token") from None

        raw_email = claims.get("email")
        if isinstance(raw_email, str) and raw_email.strip():
            email = raw_email.strip().lower()
            if email not in self.config.allowed_emails:
                raise AccessError("email_not_allowed")
            return AccessIdentity(
                subject=email,
                email=email,
                sub=str(claims.get("sub") or ""),
                auth_method="access_jwt",
            )

        raw_cn = claims.get("common_name")
        cn = raw_cn.strip() if isinstance(raw_cn, str) else ""
        if not cn:
            raise AccessError("missing_identity")
        if cn not in self.config.allowed_service_tokens:
            raise AccessError("service_token_not_allowed")
        return AccessIdentity(
            subject=f"service:{cn}",
            common_name=cn,
            sub=str(claims.get("sub") or ""),
            is_service_token=True,
            auth_method="access_jwt",
        )

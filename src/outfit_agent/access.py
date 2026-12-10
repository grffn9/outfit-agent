"""Cloudflare Access JWT verification, JWKS caching, and fail-closed startup configuration."""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import jwt
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

from . import http
from .config import ConfigError

JWKS_TTL_SECONDS = 3600.0
UNKNOWN_KID_COOLDOWN_SECONDS = 60.0
MAX_CLOCK_SKEW_SECONDS = 60
ALLOWED_ALGORITHMS = ("RS256",)
ACCESS_JWT_HEADER = "Cf-Access-Jwt-Assertion"


class StartupConfigError(ConfigError):
    """Raised when required web security configuration is missing or unsafe."""


class AccessDenied(Exception):
    """Raised on any authentication or authorization failure with a safe category."""

    def __init__(self, category: str):
        super().__init__(category)
        self.category = category


@dataclass(frozen=True)
class VerifiedIdentity:
    """Verified downstream request identity produced only by AccessVerifier."""

    kind: str  # "user" | "service"
    email: str = ""
    common_name: str = ""
    sub: str = ""
    is_dev: bool = False

    @property
    def key(self) -> str:
        if self.kind == "service":
            return f"service:{self.common_name}"
        return f"user:{self.email}"

    @property
    def display_name(self) -> str:
        return self.email or self.common_name


def parse_allowed_emails(raw: str) -> frozenset[str]:
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


def parse_allowed_service_tokens(raw: str) -> frozenset[str]:
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def normalize_team_domain(raw: str) -> str:
    value = raw.strip().rstrip("/")
    if not value:
        raise StartupConfigError("CF_ACCESS_TEAM_DOMAIN must not be empty")
    if "://" not in value:
        value = f"https://{value}"
    try:
        parts = urlsplit(value)
        # Accessing port validates an explicit port in the configured authority.
        _ = parts.port
    except ValueError as err:
        raise StartupConfigError("Invalid CF_ACCESS_TEAM_DOMAIN") from err
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.path
        or parts.query
        or parts.fragment
    ):
        raise StartupConfigError(
            "CF_ACCESS_TEAM_DOMAIN must be an HTTPS origin, e.g. https://team.cloudflareaccess.com"
        )
    return f"https://{parts.netloc}"


@dataclass(frozen=True)
class AccessConfig:
    """Validated startup configuration for Cloudflare Access or explicit dev mode."""

    app_env: str
    team_domain: str
    certs_url: str
    aud: str
    allowed_emails: frozenset[str]
    allowed_service_tokens: frozenset[str]
    app_secret: bytes
    dev_email: str = ""

    @property
    def is_dev_identity(self) -> bool:
        return bool(self.dev_email)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> AccessConfig:
        app_env = (env.get("APP_ENV") or "").strip().lower()
        is_dev = app_env == "development"
        dev_email = (env.get("DEV_AUTH_EMAIL") or "").strip().lower()

        if dev_email and not is_dev:
            raise StartupConfigError("DEV_AUTH_EMAIL is only permitted when APP_ENV=development")

        secret_names = ("APP_SECRET_KEY", "ENCRYPTION_KEY", "SECRET_KEY")
        configured = [env[name].strip() for name in secret_names if name in env]
        app_secret_raw = next((value for value in configured if value), "")
        if not is_dev and configured and not app_secret_raw:
            raise StartupConfigError("Configured application secret must not be blank")
        app_secret = app_secret_raw.encode() if app_secret_raw else secrets.token_bytes(32)

        if is_dev and dev_email:
            return cls(
                app_env=app_env,
                team_domain="",
                certs_url="",
                aud="",
                allowed_emails=frozenset(),
                allowed_service_tokens=frozenset(),
                app_secret=app_secret,
                dev_email=dev_email,
            )

        raw_domain = (env.get("CF_ACCESS_TEAM_DOMAIN") or "").strip()
        aud = (env.get("CF_ACCESS_AUD") or "").strip()
        allowed_emails = parse_allowed_emails(env.get("ALLOWED_EMAILS") or "")
        allowed_service_tokens = parse_allowed_service_tokens(
            env.get("ALLOWED_SERVICE_TOKENS") or ""
        )

        missing = []
        if not raw_domain:
            missing.append("CF_ACCESS_TEAM_DOMAIN")
        if not aud:
            missing.append("CF_ACCESS_AUD")
        if not allowed_emails:
            missing.append("ALLOWED_EMAILS")
        if missing:
            raise StartupConfigError(
                f"Missing required Cloudflare Access configuration: {', '.join(missing)}"
            )

        team_domain = normalize_team_domain(raw_domain)
        return cls(
            app_env=app_env or "production",
            team_domain=team_domain,
            certs_url=f"{team_domain}/cdn-cgi/access/certs",
            aud=aud,
            allowed_emails=allowed_emails,
            allowed_service_tokens=allowed_service_tokens,
            app_secret=app_secret,
            dev_email="",
        )


def fetch_jwks_json(certs_url: str) -> dict:
    try:
        raw = http.request(
            certs_url,
            headers={"Accept": "application/json"},
            retries=1,
            timeout=10,
            allow_redirects=False,
        )
        data = json.loads(raw.decode("utf-8"))
    except (http.FetchError, UnicodeDecodeError, json.JSONDecodeError) as err:
        raise AccessDenied("jwks_fetch_failed") from err
    if not isinstance(data, dict):
        raise AccessDenied("jwks_invalid_payload")
    return data


def extract_rsa_keys(bundle: Mapping[str, object]) -> dict[str, RSAPublicKey]:
    """Parse RS256-capable RSA public keys from a Cloudflare Access certs bundle."""
    keys: dict[str, RSAPublicKey] = {}

    raw_keys = bundle.get("keys")
    if isinstance(raw_keys, list):
        for entry in raw_keys:
            if not isinstance(entry, dict):
                continue
            kid = entry.get("kid")
            kty = entry.get("kty")
            alg = entry.get("alg")
            if not isinstance(kid, str) or not kid.strip() or kty != "RSA":
                continue
            if alg is not None and alg != "RS256":
                continue
            try:
                jwk_obj = jwt.PyJWK.from_dict(entry)
            except jwt.PyJWKError:
                continue
            if isinstance(jwk_obj.key, RSAPublicKey):
                keys[kid] = jwk_obj.key

    cert_entries: list[dict] = []
    public_certs = bundle.get("public_certs")
    if isinstance(public_certs, list):
        cert_entries.extend(c for c in public_certs if isinstance(c, dict))
    public_cert = bundle.get("public_cert")
    if isinstance(public_cert, dict):
        cert_entries.append(public_cert)

    for entry in cert_entries:
        kid = entry.get("kid")
        pem = entry.get("cert")
        if (
            not isinstance(kid, str)
            or not kid.strip()
            or kid in keys
            or not isinstance(pem, str)
            or not pem.strip()
        ):
            continue
        try:
            cert = x509.load_pem_x509_certificate(pem.encode("utf-8"))
            pub = cert.public_key()
        except ValueError:
            continue
        if isinstance(pub, RSAPublicKey):
            keys[kid] = pub

    return keys


class JWKSCache:
    """Thread-safe JWKS cache with 1-hour TTL and 1-minute unknown-kid refresh cooldown."""

    def __init__(
        self,
        certs_url: str,
        *,
        fetcher: Callable[[str], dict] = fetch_jwks_json,
        clock: Callable[[], float] = time.monotonic,
        ttl_seconds: float = JWKS_TTL_SECONDS,
        unknown_kid_cooldown_seconds: float = UNKNOWN_KID_COOLDOWN_SECONDS,
    ):
        self.certs_url = certs_url
        self.fetcher = fetcher
        self.clock = clock
        self.ttl_seconds = ttl_seconds
        self.unknown_kid_cooldown_seconds = unknown_kid_cooldown_seconds
        self._lock = threading.Lock()
        self._keys: dict[str, RSAPublicKey] = {}
        self._fetched_at: float | None = None
        self._last_refresh_attempt: float | None = None

    def get_key(self, kid: str) -> RSAPublicKey:
        with self._lock:
            now = self.clock()
            expired = self._fetched_at is None or (now - self._fetched_at) >= self.ttl_seconds
            key = self._keys.get(kid)
            if not expired and key is not None:
                return key

            if (
                self._last_refresh_attempt is not None
                and (now - self._last_refresh_attempt) < self.unknown_kid_cooldown_seconds
            ):
                raise AccessDenied("unknown_kid_rate_limited")

            initial_load = self._fetched_at is None
            self._last_refresh_attempt = now
            self._refresh_locked(now)
            key = self._keys.get(kid)
            if key is None:
                raise AccessDenied("unknown_kid")
            if initial_load:
                # A successful initial lookup leaves the first rotation refresh available.
                self._last_refresh_attempt = None
            return key

    def _refresh_locked(self, now: float) -> None:
        bundle = self.fetcher(self.certs_url)
        keys = extract_rsa_keys(bundle)
        if not keys:
            raise AccessDenied("jwks_empty")
        self._keys = keys
        self._fetched_at = now


def _header_ci(headers: Mapping[str, str], target: str) -> str:
    lowered = target.lower()
    for name, value in headers.items():
        if name.lower() == lowered:
            return value
    return ""


class AccessVerifier:
    """Single Access authentication & allowlist enforcement layer for all web routes."""

    def __init__(
        self,
        config: AccessConfig,
        *,
        jwks_cache: JWKSCache | None = None,
        fetcher: Callable[[str], dict] = fetch_jwks_json,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.jwks_cache = jwks_cache or (
            None
            if config.is_dev_identity
            else JWKSCache(config.certs_url, fetcher=fetcher, clock=clock)
        )

    def authenticate(self, headers: Mapping[str, str]) -> VerifiedIdentity:
        if self.config.is_dev_identity:
            return VerifiedIdentity(
                kind="user",
                email=self.config.dev_email,
                sub="dev-local",
                is_dev=True,
            )

        token = _header_ci(headers, ACCESS_JWT_HEADER).strip()
        if not token:
            raise AccessDenied("missing_assertion")

        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError as err:
            raise AccessDenied("malformed_header") from err

        if header.get("alg") != "RS256":
            raise AccessDenied("disallowed_algorithm")

        kid = header.get("kid")
        if not isinstance(kid, str) or not kid.strip():
            raise AccessDenied("missing_kid")

        assert self.jwks_cache is not None
        signing_key = self.jwks_cache.get_key(kid)

        try:
            claims = jwt.decode(
                token,
                key=signing_key,
                algorithms=list(ALLOWED_ALGORITHMS),
                audience=self.config.aud,
                issuer=self.config.team_domain,
                leeway=MAX_CLOCK_SKEW_SECONDS,
                options={
                    "require": ["exp", "iat", "iss", "aud"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_iat": True,
                    "verify_iss": True,
                    "verify_aud": True,
                },
            )
        except jwt.ExpiredSignatureError as err:
            raise AccessDenied("expired_token") from err
        except jwt.ImmatureSignatureError as err:
            raise AccessDenied("immature_token") from err
        except jwt.InvalidIssuerError as err:
            raise AccessDenied("invalid_issuer") from err
        except jwt.InvalidAudienceError as err:
            raise AccessDenied("invalid_audience") from err
        except jwt.InvalidSignatureError as err:
            raise AccessDenied("invalid_signature") from err
        except jwt.InvalidAlgorithmError as err:
            raise AccessDenied("disallowed_algorithm") from err
        except jwt.MissingRequiredClaimError as err:
            raise AccessDenied("missing_claim") from err
        except jwt.InvalidTokenError as err:
            raise AccessDenied("invalid_token") from err

        return self._authorize_claims(claims)

    def _authorize_claims(self, claims: Mapping[str, object]) -> VerifiedIdentity:
        raw_email = claims.get("email")
        if raw_email is not None:
            if not isinstance(raw_email, str):
                raise AccessDenied("invalid_claims")
            email = raw_email.strip().lower()
            if email:
                if email not in self.config.allowed_emails:
                    raise AccessDenied("email_not_allowed")
                return VerifiedIdentity(
                    kind="user",
                    email=email,
                    sub=str(claims.get("sub") or ""),
                )

        raw_cn = claims.get("common_name")
        if isinstance(raw_cn, str):
            common_name = raw_cn.strip()
            if common_name and common_name in self.config.allowed_service_tokens:
                return VerifiedIdentity(
                    kind="service",
                    common_name=common_name,
                    sub=str(claims.get("sub") or ""),
                )
            if common_name:
                raise AccessDenied("service_token_not_allowed")

        raise AccessDenied("missing_identity")

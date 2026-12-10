"""Unit tests for Cloudflare Access startup validation, JWKS caching, and JWT verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from outfit_agent.access import (
    JWKS_TTL_SECONDS,
    UNKNOWN_KID_COOLDOWN_SECONDS,
    AccessConfig,
    AccessDenied,
    AccessVerifier,
    JWKSCache,
    StartupConfigError,
)

TEAM_DOMAIN = "https://team.cloudflareaccess.com"
AUD = "aud-tag-123"
SECRET = "super-secret-key-for-tests-32bytes"


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_int(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    return _b64u(value.to_bytes(length, "big"))


def _json_b64u(obj: dict) -> str:
    return _b64u(json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8"))


class _RSAKey:
    def __init__(self, kid: str):
        self.kid = kid
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, kid)])
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(self.private_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(hours=1))
            .not_valid_after(now + timedelta(days=7))
            .sign(self.private_key, hashes.SHA256())
        )
        self.cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")

    def jwk(self) -> dict:
        nums = self.private_key.public_key().public_numbers()
        return {
            "kty": "RSA",
            "kid": self.kid,
            "use": "sig",
            "alg": "RS256",
            "n": _b64u_int(nums.n),
            "e": _b64u_int(nums.e),
        }

    def sign(self, claims: dict, *, alg: str = "RS256", kid: str | None = None) -> str:
        header: dict[str, object] = {"alg": alg, "typ": "JWT"}
        resolved_kid = self.kid if kid is None else kid
        if resolved_kid:
            header["kid"] = resolved_kid
        signing_input = f"{_json_b64u(header)}.{_json_b64u(claims)}".encode("ascii")
        sig = self.private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input.decode('ascii')}.{_b64u(sig)}"


def _claims(
    *,
    email: str | None = "alice@example.com",
    common_name: str | None = None,
    iss: str = TEAM_DOMAIN,
    aud: str | list[str] = AUD,
    exp_offset: int = 600,
    nbf_offset: int | None = -5,
    iat_offset: int = -5,
) -> dict:
    now = int(time.time())
    payload: dict[str, object] = {
        "iss": iss,
        "aud": [aud] if isinstance(aud, str) else aud,
        "iat": now + iat_offset,
        "exp": now + exp_offset,
        "sub": "sub-123",
    }
    if nbf_offset is not None:
        payload["nbf"] = now + nbf_offset
    if email is not None:
        payload["email"] = email
    if common_name is not None:
        payload["common_name"] = common_name
    return payload


def _base_prod_env(**overrides: str | None) -> dict[str, str]:
    env = {
        "APP_ENV": "production",
        "APP_SECRET_KEY": SECRET,
        "CF_ACCESS_TEAM_DOMAIN": TEAM_DOMAIN,
        "CF_ACCESS_AUD": AUD,
        "ALLOWED_EMAILS": "  ALICE@EXAMPLE.COM , bob@example.com  ",
        "ALLOWED_SERVICE_TOKENS": " ci-probe ",
    }
    for k, v in overrides.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


@pytest.mark.parametrize(
    "overrides",
    [
        {"CF_ACCESS_TEAM_DOMAIN": ""},
        {"CF_ACCESS_TEAM_DOMAIN": None},
        {"CF_ACCESS_AUD": "  "},
        {"CF_ACCESS_AUD": None},
        {"ALLOWED_EMAILS": ""},
        {"ALLOWED_EMAILS": " ,  "},
        {"APP_SECRET_KEY": ""},
        {"APP_ENV": None, "CF_ACCESS_AUD": ""},
        {"APP_ENV": None, "APP_SECRET_KEY": ""},
        {"APP_ENV": "production", "DEV_AUTH_EMAIL": "alice@example.com"},
        {"APP_ENV": None, "DEV_AUTH_EMAIL": "alice@example.com"},
        {"APP_ENV": "development", "CF_ACCESS_AUD": "", "ALLOWED_EMAILS": ""},
    ],
)
def test_startup_config_fails_closed(overrides: dict[str, str | None]) -> None:
    with pytest.raises(StartupConfigError):
        AccessConfig.from_env(_base_prod_env(**overrides))


def test_startup_config_normalizes_domain_and_allowlists() -> None:
    cfg = AccessConfig.from_env(
        _base_prod_env(
            CF_ACCESS_TEAM_DOMAIN="team.cloudflareaccess.com/",
            ALLOWED_EMAILS="  Alice@Example.COM , bob@example.com ",
            ALLOWED_SERVICE_TOKENS=" probe-1 , probe-2 ",
        )
    )
    assert cfg.team_domain == "https://team.cloudflareaccess.com"
    assert cfg.certs_url == "https://team.cloudflareaccess.com/cdn-cgi/access/certs"
    assert cfg.allowed_emails == frozenset({"alice@example.com", "bob@example.com"})
    assert cfg.allowed_service_tokens == frozenset({"probe-1", "probe-2"})
    assert not cfg.is_dev_identity


@pytest.mark.parametrize("app_env", ["production", None])
def test_startup_needs_only_access_settings(app_env: str | None) -> None:
    env = _base_prod_env(APP_ENV=app_env, APP_SECRET_KEY=None, ALLOWED_SERVICE_TOKENS=None)
    first = AccessConfig.from_env(env)
    assert not first.is_dev_identity
    assert len(first.app_secret) == 32
    assert first.app_secret != AccessConfig.from_env(env).app_secret


@pytest.mark.parametrize(
    "domain",
    [
        "http://team.cloudflareaccess.com",
        "https://user@team.cloudflareaccess.com",
        "https://team.cloudflareaccess.com/path",
        "https://team.cloudflareaccess.com?query",
        "https://team.cloudflareaccess.com#fragment",
    ],
)
def test_startup_requires_https_team_origin(domain: str) -> None:
    with pytest.raises(StartupConfigError):
        AccessConfig.from_env(_base_prod_env(CF_ACCESS_TEAM_DOMAIN=domain))


def test_startup_config_explicit_dev_mode() -> None:
    cfg = AccessConfig.from_env(
        {
            "APP_ENV": "development",
            "DEV_AUTH_EMAIL": "  Alice@Example.com ",
        }
    )
    assert cfg.is_dev_identity
    assert cfg.dev_email == "alice@example.com"


def test_jwks_caching_ttl_rotation_and_rate_limiting() -> None:
    k1 = _RSAKey("k1")
    k2 = _RSAKey("k2")
    bundles = [{"keys": [k1.jwk()]}]
    fetches = 0
    now = 1000.0

    def fetch(_url: str) -> dict:
        nonlocal fetches
        fetches += 1
        return bundles[-1]

    cache = JWKSCache(TEAM_DOMAIN + "/cdn-cgi/access/certs", fetcher=fetch, clock=lambda: now)

    # Initial fetch populates cache; subsequent reads within 1 hour reuse cached key.
    assert cache.get_key("k1") is not None
    assert fetches == 1
    now += 300.0
    assert cache.get_key("k1") is not None
    assert fetches == 1

    # Rotation publishes k2 -> unknown kid triggers 1 immediate refresh.
    bundles.append({"keys": [k1.jwk(), k2.jwk()]})
    now += 1.0
    assert cache.get_key("k2") is not None
    assert fetches == 2

    # Unknown kid burst within 60 seconds is rate-limited (no extra upstream fetch).
    for _ in range(5):
        now += 5.0
        with pytest.raises(AccessDenied) as exc:
            cache.get_key("missing-kid")
        assert exc.value.category == "unknown_kid_rate_limited"
    assert fetches == 2

    # Once cooldown passes, unknown kid may refresh once again.
    now += UNKNOWN_KID_COOLDOWN_SECONDS
    with pytest.raises(AccessDenied) as exc2:
        cache.get_key("still-missing")
    assert exc2.value.category == "unknown_kid"
    assert fetches == 3

    # After 1 hour TTL expires, cache refreshes automatically.
    now += JWKS_TTL_SECONDS
    assert cache.get_key("k2") is not None
    assert fetches == 4


def test_jwks_supports_public_certs_pem_fallback() -> None:
    k1 = _RSAKey("pem-only")
    cache = JWKSCache(
        TEAM_DOMAIN + "/cdn-cgi/access/certs",
        fetcher=lambda _u: {"keys": [], "public_certs": [{"kid": k1.kid, "cert": k1.cert_pem}]},
    )
    assert cache.get_key("pem-only") is not None


@pytest.mark.parametrize("warm_cache", [False, True])
@pytest.mark.parametrize("fetch_fails", [False, True])
def test_jwks_cooldown_after_initial_or_expired_miss(warm_cache: bool, fetch_fails: bool) -> None:
    now = 0.0
    calls = []
    bundle = {"keys": [_RSAKey("known").jwk()]}

    def fetch(url: str) -> dict:
        calls.append(url)
        if now == JWKS_TTL_SECONDS and fetch_fails:
            raise AccessDenied("jwks_fetch_failed")
        return bundle

    cache = JWKSCache(TEAM_DOMAIN + "/cdn-cgi/access/certs", fetcher=fetch, clock=lambda: now)
    if warm_cache:
        cache.get_key("known")
    now += JWKS_TTL_SECONDS
    with pytest.raises(AccessDenied, match="jwks_fetch_failed" if fetch_fails else "unknown_kid"):
        cache.get_key("unknown")
    after_miss = len(calls)
    now += UNKNOWN_KID_COOLDOWN_SECONDS - 1
    with pytest.raises(AccessDenied, match="rate_limited"):
        cache.get_key("other")
    if fetch_fails:
        with pytest.raises(AccessDenied):
            cache.get_key("known")
    assert len(calls) == after_miss
    now += 1
    with pytest.raises(AccessDenied, match="unknown_kid"):
        cache.get_key("unknown")
    assert len(calls) == after_miss + 1


def test_access_verifier_accepts_valid_user_and_service_tokens() -> None:
    k1 = _RSAKey("k1")
    cfg = AccessConfig.from_env(_base_prod_env())
    verifier = AccessVerifier(cfg, fetcher=lambda _u: {"keys": [k1.jwk()]})

    user_tok = k1.sign(_claims(email="  ALICE@example.com "))
    ident = verifier.authenticate({"cf-access-jwt-assertion": user_tok})
    assert ident.kind == "user"
    assert ident.email == "alice@example.com"

    svc_tok = k1.sign(_claims(email=None, common_name="ci-probe"))
    svc_ident = verifier.authenticate({"Cf-Access-Jwt-Assertion": svc_tok})
    assert svc_ident.kind == "service"
    assert svc_ident.common_name == "ci-probe"


def test_access_verifier_allows_up_to_60s_clock_skew_and_rejects_beyond() -> None:
    k1 = _RSAKey("k1")
    cfg = AccessConfig.from_env(_base_prod_env())
    verifier = AccessVerifier(cfg, fetcher=lambda _u: {"keys": [k1.jwk()]})

    within_skew = k1.sign(_claims(exp_offset=-30, nbf_offset=30))
    assert (
        verifier.authenticate({"Cf-Access-Jwt-Assertion": within_skew}).email == "alice@example.com"
    )

    expired = k1.sign(_claims(exp_offset=-90))
    with pytest.raises(AccessDenied) as exc_exp:
        verifier.authenticate({"Cf-Access-Jwt-Assertion": expired})
    assert exc_exp.value.category == "expired_token"

    immature_nbf = k1.sign(_claims(nbf_offset=90))
    with pytest.raises(AccessDenied) as exc_nbf:
        verifier.authenticate({"Cf-Access-Jwt-Assertion": immature_nbf})
    assert exc_nbf.value.category == "immature_token"

    future_iat = k1.sign(_claims(iat_offset=120))
    with pytest.raises(AccessDenied) as exc_iat:
        verifier.authenticate({"Cf-Access-Jwt-Assertion": future_iat})
    assert exc_iat.value.category == "immature_token"


def test_access_verifier_rejects_invalid_headers_algs_claims_and_allowlists() -> None:
    k1 = _RSAKey("k1")
    cfg = AccessConfig.from_env(_base_prod_env())
    verifier = AccessVerifier(cfg, fetcher=lambda _u: {"keys": [k1.jwk()]})

    # Claimed email headers or cookies alone fail.
    with pytest.raises(AccessDenied, match="missing_assertion"):
        verifier.authenticate(
            {
                "Cookie": "CF_Authorization=fake",
                "Cf-Access-Authenticated-User-Email": "alice@example.com",
                "X-Forwarded-Email": "alice@example.com",
            }
        )

    # HS256 and alg=none are rejected.
    hs_header = _json_b64u({"alg": "HS256", "typ": "JWT", "kid": "k1"})
    hs_body = _json_b64u(_claims())
    hs_sig = _b64u(hmac.new(b"secret", f"{hs_header}.{hs_body}".encode(), hashlib.sha256).digest())
    with pytest.raises(AccessDenied, match="disallowed_algorithm"):
        verifier.authenticate({"Cf-Access-Jwt-Assertion": f"{hs_header}.{hs_body}.{hs_sig}"})

    none_tok = f"{_json_b64u({'alg': 'none', 'typ': 'JWT', 'kid': 'k1'})}.{hs_body}."
    with pytest.raises(AccessDenied, match="disallowed_algorithm"):
        verifier.authenticate({"Cf-Access-Jwt-Assertion": none_tok})

    # Missing kid
    no_kid_tok = k1.sign(_claims(), kid="")
    with pytest.raises(AccessDenied, match="missing_kid"):
        verifier.authenticate({"Cf-Access-Jwt-Assertion": no_kid_tok})

    # Tampered signature
    valid_tok = k1.sign(_claims())
    head, body, sig = valid_tok.split(".")
    tampered = f"{head}.{body}.{'A' if sig[:1] != 'A' else 'B'}{sig[1:]}"
    with pytest.raises(AccessDenied, match="invalid_signature"):
        verifier.authenticate({"Cf-Access-Jwt-Assertion": tampered})

    # Wrong issuer / audience
    with pytest.raises(AccessDenied, match="invalid_issuer"):
        verifier.authenticate(
            {"Cf-Access-Jwt-Assertion": k1.sign(_claims(iss="https://evil.test"))}
        )
    with pytest.raises(AccessDenied, match="invalid_audience"):
        verifier.authenticate({"Cf-Access-Jwt-Assertion": k1.sign(_claims(aud="other-aud"))})

    # Unlisted email (even if common_name matches service allowlist)
    with pytest.raises(AccessDenied, match="email_not_allowed"):
        verifier.authenticate(
            {
                "Cf-Access-Jwt-Assertion": k1.sign(
                    _claims(email="mallory@example.com", common_name="ci-probe")
                )
            }
        )

    # Unlisted service token
    with pytest.raises(AccessDenied, match="service_token_not_allowed"):
        verifier.authenticate(
            {"Cf-Access-Jwt-Assertion": k1.sign(_claims(email=None, common_name="rogue-svc"))}
        )


def test_dev_mode_ignores_request_headers() -> None:
    cfg = AccessConfig.from_env({"APP_ENV": "development", "DEV_AUTH_EMAIL": "alice@example.com"})
    verifier = AccessVerifier(cfg)
    ident = verifier.authenticate(
        {
            "Cf-Access-Authenticated-User-Email": "bob@example.com",
            "X-Dev-Email": "bob@example.com",
        }
    )
    assert ident.email == "alice@example.com"
    assert ident.is_dev

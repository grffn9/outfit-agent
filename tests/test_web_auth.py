"""Unit tests for `outfit web`: startup fail-closed, Access JWT/JWKS, allowlists, and CSRF."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from outfit_agent import access, cli, web
from outfit_agent.access import (
    ACCESS_HEADER,
    JWKS_REFRESH_COOLDOWN_SECONDS,
    JWKS_TTL_SECONDS,
    AccessError,
    AccessVerifier,
    StartupConfigError,
    load_access_config,
)
from outfit_agent.web import WebApp, WebRequest

TEAM_DOMAIN = "https://testteam.cloudflareaccess.com"
AUD = "test-aud-tag-123"
ALICE = "alice@example.com"
BOB = "bob@example.com"
SECRET = "super-secret-encryption-key-for-tests"


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_int(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    return _b64u(value.to_bytes(length, "big"))


def _json_b64u(obj: dict) -> str:
    return _b64u(json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8"))


class KeyPair:
    def __init__(self, kid: str):
        self.kid = kid
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"cf-{kid}")])
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(self.private_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(hours=1))
            .not_valid_after(now + timedelta(days=30))
            .sign(self.private_key, hashes.SHA256())
        )
        self.cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")

    def jwk(self) -> dict:
        numbers = self.private_key.public_key().public_numbers()
        return {
            "kty": "RSA",
            "kid": self.kid,
            "use": "sig",
            "alg": "RS256",
            "n": _b64u_int(numbers.n),
            "e": _b64u_int(numbers.e),
        }

    def sign(self, payload: dict, *, alg: str = "RS256", kid: str | None = None) -> str:
        header: dict = {"alg": alg, "typ": "JWT"}
        if kid is not None:
            header["kid"] = kid
        elif kid is None and "kid" not in header:
            header["kid"] = self.kid
        signing_input = f"{_json_b64u(header)}.{_json_b64u(payload)}".encode("ascii")
        sig = self.private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input.decode('ascii')}.{_b64u(sig)}"


def _sign_hs256(secret: bytes, payload: dict, kid: str = "k1") -> str:
    header = {"alg": "HS256", "typ": "JWT", "kid": kid}
    signing_input = f"{_json_b64u(header)}.{_json_b64u(payload)}".encode("ascii")
    sig = hmac.new(secret, signing_input, hashlib.sha256).digest()
    return f"{signing_input.decode('ascii')}.{_b64u(sig)}"


def _sign_none(payload: dict, kid: str = "k1") -> str:
    header = {"alg": "none", "typ": "JWT", "kid": kid}
    return f"{_json_b64u(header)}.{_json_b64u(payload)}."


def _user_claims(
    email: str = ALICE,
    *,
    iss: str = TEAM_DOMAIN,
    aud: str | list[str] = AUD,
    now: float | None = None,
    exp_offset: int = 300,
    nbf_offset: int | None = -5,
    iat_offset: int = -5,
) -> dict:
    base = int(time.time() if now is None else now)
    claims: dict = {
        "iss": iss,
        "aud": [aud] if isinstance(aud, str) else list(aud),
        "email": email,
        "sub": "sub-user-1",
        "iat": base + iat_offset,
        "exp": base + exp_offset,
    }
    if nbf_offset is not None:
        claims["nbf"] = base + nbf_offset
    return claims


def _service_claims(
    common_name: str,
    *,
    iss: str = TEAM_DOMAIN,
    aud: str | list[str] = AUD,
    now: float | None = None,
) -> dict:
    base = int(time.time() if now is None else now)
    return {
        "iss": iss,
        "aud": [aud] if isinstance(aud, str) else list(aud),
        "common_name": common_name,
        "sub": "",
        "iat": base - 5,
        "nbf": base - 5,
        "exp": base + 300,
    }


def _prod_env(**overrides: str | None) -> dict[str, str]:
    env: dict[str, str] = {
        "APP_ENV": "production",
        "APP_SECRET_KEY": SECRET,
        "CF_ACCESS_TEAM_DOMAIN": TEAM_DOMAIN,
        "CF_ACCESS_AUD": AUD,
        "ALLOWED_EMAILS": f"  {ALICE.upper()} , {BOB}  ",
        "ALLOWED_SERVICE_TOKENS": " ci-probe , uptime-bot ",
    }
    for k, v in overrides.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


@pytest.fixture(scope="module")
def key1() -> KeyPair:
    return KeyPair("k1")


@pytest.fixture(scope="module")
def key2() -> KeyPair:
    return KeyPair("k2")


# ---- startup validation ------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"CF_ACCESS_TEAM_DOMAIN": ""},
        {"CF_ACCESS_TEAM_DOMAIN": None},
        {"CF_ACCESS_AUD": "   "},
        {"CF_ACCESS_AUD": None},
        {"ALLOWED_EMAILS": ""},
        {"ALLOWED_EMAILS": " ,  "},
        {"ALLOWED_EMAILS": None},
        {"APP_SECRET_KEY": ""},
        {"APP_SECRET_KEY": None},
        {"APP_ENV": None, "CF_ACCESS_TEAM_DOMAIN": ""},
        {"APP_ENV": None, "CF_ACCESS_AUD": ""},
        {"APP_ENV": None, "ALLOWED_EMAILS": ""},
        {"APP_ENV": None, "APP_SECRET_KEY": ""},
        {"APP_ENV": "staging", "CF_ACCESS_AUD": ""},
        {"DEV_AUTH_EMAIL": ALICE},
        {"APP_ENV": None, "DEV_AUTH_EMAIL": ALICE},
        {"APP_ENV": "staging", "DEV_AUTH_EMAIL": ALICE},
    ],
)
def test_startup_fails_closed_in_production_and_unset_env(tmp_path, overrides):
    env = _prod_env(**overrides)
    with pytest.raises(StartupConfigError):
        load_access_config(env, root=tmp_path)


def test_startup_development_mode_requires_valid_dev_email_or_access_config(tmp_path):
    with pytest.raises(StartupConfigError):
        load_access_config(
            {"APP_ENV": "development", "APP_SECRET_KEY": SECRET},
            root=tmp_path,
        )
    with pytest.raises(StartupConfigError):
        load_access_config(
            {"APP_ENV": "development", "DEV_AUTH_EMAIL": "not-an-email"},
            root=tmp_path,
        )

    cfg = load_access_config(
        {"APP_ENV": "development", "DEV_AUTH_EMAIL": "  Alice@Example.COM "},
        root=tmp_path,
    )
    assert cfg.is_dev is True
    assert cfg.dev_auth_email == ALICE
    assert cfg.secret_key
    assert any("development" in w.lower() for w in cfg.startup_warnings)
    assert SECRET not in repr(cfg)


def test_startup_normalizes_team_domain_port_and_web_data(tmp_path):
    cfg = load_access_config(
        _prod_env(
            CF_ACCESS_TEAM_DOMAIN="myteam.cloudflareaccess.com/",
            APP_HOST="0.0.0.0",
            APP_PORT="9090",
            OUTFIT_WEB_DATA="custom/web",
        ),
        root=tmp_path,
    )
    assert cfg.team_domain == "https://myteam.cloudflareaccess.com"
    assert cfg.certs_url == "https://myteam.cloudflareaccess.com/cdn-cgi/access/certs"
    assert cfg.logout_url == "https://myteam.cloudflareaccess.com/cdn-cgi/access/logout"
    assert cfg.host == "0.0.0.0"
    assert cfg.port == 9090
    assert cfg.web_data == tmp_path / "custom/web"

    with pytest.raises(StartupConfigError):
        load_access_config(_prod_env(APP_PORT="not-a-number"), root=tmp_path)
    with pytest.raises(StartupConfigError):
        load_access_config(_prod_env(APP_PORT="70000"), root=tmp_path)


def test_cli_web_invokes_run_web_and_exits_nonzero_on_bad_config(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("OUTFIT_HOME", str(tmp_path))
    for k in (
        "APP_ENV",
        "APP_SECRET_KEY",
        "CF_ACCESS_TEAM_DOMAIN",
        "CF_ACCESS_AUD",
        "ALLOWED_EMAILS",
        "DEV_AUTH_EMAIL",
    ):
        monkeypatch.delenv(k, raising=False)

    assert cli.main(["web"]) == 1
    assert "error:" in capsys.readouterr().err.lower()

    for k, v in _prod_env().items():
        monkeypatch.setenv(k, v)
    seen = []
    monkeypatch.setattr(
        web, "run_web", lambda cfg, app_config=None: seen.append((cfg.host, cfg.port, app_config))
    )
    assert cli.main(["web", "--host", "127.0.0.1", "--port", "8123"]) == 0
    assert len(seen) == 1
    assert seen[0][:2] == ("127.0.0.1", 8123)


# ---- JWT / JWKS verification, caching, rotation & rate limiting --------------------------


def test_verifier_accepts_valid_jwt_and_case_insensitive_header(tmp_path, key1):
    cfg = load_access_config(_prod_env(), root=tmp_path)
    fetches = []

    def fetch_jwks(url):
        fetches.append(url)
        return {"keys": [key1.jwk()]}

    verifier = AccessVerifier(cfg, fetch_json=fetch_jwks)
    tok = key1.sign(_user_claims("  ALICE@example.com  "))
    ident = verifier.verify({"cf-access-jwt-assertion": tok})
    assert ident.email == ALICE
    assert ident.subject == ALICE
    assert ident.is_service_token is False
    assert fetches == [f"{TEAM_DOMAIN}/cdn-cgi/access/certs"]


def test_verifier_rejects_bad_tokens_and_alg_confusion(tmp_path, key1, key2):
    cfg = load_access_config(_prod_env(), root=tmp_path)
    verifier = AccessVerifier(cfg, fetch_json=lambda _u: {"keys": [key1.jwk()]})

    valid = key1.sign(_user_claims(ALICE))
    head, payload, sig = valid.split(".")
    tampered = f"{head}.{payload}.{('A' if sig[:1] != 'A' else 'B') + sig[1:]}"

    missing_kid_tok = (
        f"{_json_b64u({'alg': 'RS256', 'typ': 'JWT'})}.{_json_b64u(_user_claims(ALICE))}." + sig
    )
    cases = [
        ("", "missing_assertion"),
        ("not-a-jwt", "malformed_token"),
        (_sign_none(_user_claims(ALICE)), "invalid_algorithm"),
        (_sign_hs256(b"secret", _user_claims(ALICE), kid=key1.kid), "invalid_algorithm"),
        (key1.sign(_user_claims(ALICE), alg="RS384"), "invalid_algorithm"),
        (missing_kid_tok, "missing_kid"),
        (key2.sign(_user_claims(ALICE)), "unknown_kid"),
        (tampered, "invalid_signature"),
        (key1.sign(_user_claims(ALICE, iss="https://evil.example")), "invalid_issuer"),
        (key1.sign(_user_claims(ALICE, aud="other-aud")), "invalid_audience"),
        (key1.sign(_user_claims(ALICE, exp_offset=-120)), "expired_token"),
        (key1.sign(_user_claims(ALICE, nbf_offset=120)), "immature_token"),
        (key1.sign(_user_claims(ALICE, iat_offset=120)), "immature_token"),
        (key1.sign(_user_claims("mallory@example.com")), "email_not_allowed"),
    ]
    for tok, expected_cat in cases:
        with pytest.raises(AccessError) as exc:
            verifier.verify({ACCESS_HEADER: tok} if tok else {})
        assert exc.value.category == expected_cat


def test_verifier_enforces_60s_skew_boundary(tmp_path, key1):
    cfg = load_access_config(_prod_env(), root=tmp_path)
    verifier = AccessVerifier(cfg, fetch_json=lambda _u: {"keys": [key1.jwk()]})
    now = int(time.time())

    # Within 60s skew is accepted.
    assert (
        verifier.verify(
            {ACCESS_HEADER: key1.sign(_user_claims(ALICE, now=now, exp_offset=-55))}
        ).email
        == ALICE
    )
    assert (
        verifier.verify(
            {ACCESS_HEADER: key1.sign(_user_claims(ALICE, now=now, nbf_offset=55, iat_offset=55))}
        ).email
        == ALICE
    )

    # Beyond 60s skew is rejected.
    with pytest.raises(AccessError) as exp_err:
        verifier.verify({ACCESS_HEADER: key1.sign(_user_claims(ALICE, now=now, exp_offset=-62))})
    assert exp_err.value.category == "expired_token"

    with pytest.raises(AccessError) as nbf_err:
        verifier.verify({ACCESS_HEADER: key1.sign(_user_claims(ALICE, now=now, nbf_offset=62))})
    assert nbf_err.value.category == "immature_token"

    with pytest.raises(AccessError) as iat_err:
        verifier.verify({ACCESS_HEADER: key1.sign(_user_claims(ALICE, now=now, iat_offset=62))})
    assert iat_err.value.category == "immature_token"


def test_jwks_caching_1h_ttl_rotation_and_1min_rate_limit(tmp_path, key1, key2):
    cfg = load_access_config(_prod_env(), root=tmp_path)
    now = [1000.0]
    published_keys = [key1.jwk()]
    fetches = []

    def fetch_jwks(url):
        fetches.append(now[0])
        return {"keys": list(published_keys)}

    verifier = AccessVerifier(cfg, fetch_json=fetch_jwks, clock=lambda: now[0])
    tok1 = key1.sign(_user_claims(ALICE))
    tok2 = key2.sign(_user_claims(ALICE))
    unknown_tok = KeyPair("k-unknown").sign(_user_claims(ALICE))

    # Cold start fetches once and caches for 1 hour.
    assert verifier.verify({ACCESS_HEADER: tok1}).email == ALICE
    now[0] += 1800.0
    assert verifier.verify({ACCESS_HEADER: tok1}).email == ALICE
    assert len(fetches) == 1

    # Key rotation: unknown kid triggers one refresh and succeeds when published.
    published_keys.append(key2.jwk())
    now[0] += 1.0
    assert verifier.verify({ACCESS_HEADER: tok2}).email == ALICE
    assert len(fetches) == 2

    # Burst of unknown kids within 60s is rate-limited (no upstream fetch).
    for _ in range(5):
        now[0] += 1.0
        with pytest.raises(AccessError) as err:
            verifier.verify({ACCESS_HEADER: unknown_tok})
        assert err.value.category == "jwks_rate_limited"
    assert len(fetches) == 2

    # After cooldown expires, one refresh is permitted again.
    now[0] += JWKS_REFRESH_COOLDOWN_SECONDS
    with pytest.raises(AccessError) as err2:
        verifier.verify({ACCESS_HEADER: unknown_tok})
    assert err2.value.category == "unknown_kid"
    assert len(fetches) == 3

    # After 1 hour TTL, cache refreshes even for known kid.
    now[0] += JWKS_TTL_SECONDS + 1.0
    assert verifier.verify({ACCESS_HEADER: tok1}).email == ALICE
    assert len(fetches) == 4


def test_jwks_supports_public_certs_fallback(tmp_path, key1):
    cfg = load_access_config(_prod_env(), root=tmp_path)
    verifier = AccessVerifier(
        cfg,
        fetch_json=lambda _u: {"public_certs": [{"kid": key1.kid, "cert": key1.cert_pem}]},
    )
    assert verifier.verify({ACCESS_HEADER: key1.sign(_user_claims(ALICE))}).email == ALICE


def test_service_token_allowlist_and_dev_mode_request_isolation(tmp_path, key1):
    cfg = load_access_config(_prod_env(), root=tmp_path)
    verifier = AccessVerifier(cfg, fetch_json=lambda _u: {"keys": [key1.jwk()]})

    svc_ident = verifier.verify({ACCESS_HEADER: key1.sign(_service_claims("ci-probe"))})
    assert svc_ident.is_service_token is True
    assert svc_ident.common_name == "ci-probe"

    with pytest.raises(AccessError) as err:
        verifier.verify({ACCESS_HEADER: key1.sign(_service_claims("evil-bot"))})
    assert err.value.category == "service_token_not_allowed"

    # Dev mode only uses DEV_AUTH_EMAIL and ignores any request headers.
    dev_cfg = load_access_config(
        {"APP_ENV": "development", "DEV_AUTH_EMAIL": ALICE},
        root=tmp_path,
    )
    dev_verifier = AccessVerifier(dev_cfg)
    ident = dev_verifier.verify(
        {
            "X-Dev-Email": BOB,
            "Cf-Access-Authenticated-User-Email": BOB,
            ACCESS_HEADER: "ignored",
        }
    )
    assert ident.email == ALICE
    assert ident.auth_method == "dev"


# ---- WebApp route coverage, sign-out, logging, and CSRF ----------------------------------


def _make_app(tmp_path, key1, *, env_overrides=None):
    cfg = load_access_config(_prod_env(**(env_overrides or {})), root=tmp_path)
    now = [1_700_000_000.0]
    app = WebApp(
        cfg,
        wall_clock=lambda: now[0],
        mono_clock=lambda: now[0],
        fetch_json=lambda _u: {"keys": [key1.jwk()]},
    )
    return app, now


def _extract_csrf(html_bytes: bytes) -> str:
    text = html_bytes.decode("utf-8")
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', text)
    assert m is not None
    return m.group(1)


def test_every_route_and_method_enforces_access_and_logs_without_secrets(tmp_path, key1, capsys):
    app, _ = _make_app(tmp_path, key1)
    alice_tok = key1.sign(_user_claims(ALICE))
    bad_tok = key1.sign(_user_claims("mallory@example.com"))

    for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
        for path in ("/", "/static/app.css", "/health", "/healthz", "/api/health", "/logout", "/x"):
            res = app.handle(
                WebRequest(
                    method,
                    path,
                    {
                        "Host": "127.0.0.1:8000",
                        "Cookie": "CF_Authorization=forged; outfit_session=forged",
                        "Cf-Access-Authenticated-User-Email": ALICE,
                        "X-Forwarded-Email": ALICE,
                        "X-Dev-Email": ALICE,
                    },
                )
            )
            assert res.status == 403
            assert ALICE not in res.body.decode("utf-8")

    # Unlisted token also gets generic 403 and raw JWT never appears in logs.
    res_bad = app.handle(WebRequest("GET", "/", {"Host": "127.0.0.1:8000", ACCESS_HEADER: bad_tok}))
    assert res_bad.status == 403
    logs = capsys.readouterr().err
    assert "auth failed" in logs
    assert bad_tok not in logs
    assert "mallory" not in logs

    # Valid user sees landing page with email, stylesheet, and Access logout link.
    home = app.handle(WebRequest("GET", "/", {"Host": "127.0.0.1:8000", ACCESS_HEADER: alice_tok}))
    assert home.status == 200
    body = home.body.decode("utf-8")
    assert ALICE in body
    assert "/cdn-cgi/access/logout" in body
    assert "/static/app.css" in body

    css = app.handle(
        WebRequest("GET", "/static/app.css", {"Host": "127.0.0.1:8000", ACCESS_HEADER: alice_tok})
    )
    assert css.status == 200
    assert b"@media" in css.body

    health = app.handle(
        WebRequest(
            "GET",
            "/health",
            {"Host": "127.0.0.1:8000", ACCESS_HEADER: key1.sign(_service_claims("ci-probe"))},
        )
    )
    assert health.status == 200
    assert json.loads(health.body.decode("utf-8")) == {"status": "ok"}

    logout = app.handle(
        WebRequest("GET", "/logout", {"Host": "127.0.0.1:8000", ACCESS_HEADER: alice_tok})
    )
    assert logout.status == 303
    assert dict(logout.headers)["Location"] == f"{TEAM_DOMAIN}/cdn-cgi/access/logout"


def test_csrf_allows_valid_same_origin_post_and_blocks_forgeries(tmp_path, key1):
    app, now = _make_app(tmp_path, key1)
    alice_tok = key1.sign(_user_claims(ALICE))
    bob_tok = key1.sign(_user_claims(BOB))

    alice_home = app.handle(
        WebRequest("GET", "/", {"Host": "127.0.0.1:8000", ACCESS_HEADER: alice_tok})
    )
    bob_home = app.handle(
        WebRequest("GET", "/", {"Host": "127.0.0.1:8000", ACCESS_HEADER: bob_tok})
    )
    alice_csrf = _extract_csrf(alice_home.body)
    bob_csrf = _extract_csrf(bob_home.body)

    # Valid same-origin POST with CSRF token succeeds.
    ok_post = app.handle(
        WebRequest(
            "POST",
            "/session/check",
            {
                "Host": "127.0.0.1:8000",
                "Origin": "http://127.0.0.1:8000",
                "Content-Type": "application/x-www-form-urlencoded",
                ACCESS_HEADER: alice_tok,
            },
            urlencode({"csrf_token": alice_csrf, "note": "ok"}).encode("utf-8"),
        )
    )
    assert ok_post.status == 303
    assert dict(ok_post.headers)["Location"] == "/?checked=1"

    # Missing CSRF token -> 403
    assert (
        app.handle(
            WebRequest(
                "POST",
                "/session/check",
                {
                    "Host": "127.0.0.1:8000",
                    "Origin": "http://127.0.0.1:8000",
                    "Content-Type": "application/x-www-form-urlencoded",
                    ACCESS_HEADER: alice_tok,
                },
                b"note=missing",
            )
        ).status
        == 403
    )

    # Cross-user CSRF token -> 403
    assert (
        app.handle(
            WebRequest(
                "POST",
                "/session/check",
                {
                    "Host": "127.0.0.1:8000",
                    "Origin": "http://127.0.0.1:8000",
                    "Content-Type": "application/x-www-form-urlencoded",
                    ACCESS_HEADER: alice_tok,
                },
                urlencode({"csrf_token": bob_csrf}).encode("utf-8"),
            )
        ).status
        == 403
    )

    # Cross-origin Origin header even with valid CSRF token -> 403
    assert (
        app.handle(
            WebRequest(
                "POST",
                "/session/check",
                {
                    "Host": "127.0.0.1:8000",
                    "Origin": "https://evil.example",
                    "Content-Type": "application/x-www-form-urlencoded",
                    ACCESS_HEADER: alice_tok,
                },
                urlencode({"csrf_token": alice_csrf}).encode("utf-8"),
            )
        ).status
        == 403
    )

    # Origin: null -> 403
    assert (
        app.handle(
            WebRequest(
                "POST",
                "/session/check",
                {
                    "Host": "127.0.0.1:8000",
                    "Origin": "null",
                    "Content-Type": "application/x-www-form-urlencoded",
                    ACCESS_HEADER: alice_tok,
                },
                urlencode({"csrf_token": alice_csrf}).encode("utf-8"),
            )
        ).status
        == 403
    )

    # Cross-origin Referer without Origin -> 403
    assert (
        app.handle(
            WebRequest(
                "POST",
                "/session/check",
                {
                    "Host": "127.0.0.1:8000",
                    "Referer": "https://evil.example/form",
                    "Content-Type": "application/x-www-form-urlencoded",
                    ACCESS_HEADER: alice_tok,
                },
                urlencode({"csrf_token": alice_csrf}).encode("utf-8"),
            )
        ).status
        == 403
    )

    # Sec-Fetch-Site: cross-site -> 403
    assert (
        app.handle(
            WebRequest(
                "POST",
                "/session/check",
                {
                    "Host": "127.0.0.1:8000",
                    "Sec-Fetch-Site": "cross-site",
                    "Content-Type": "application/x-www-form-urlencoded",
                    ACCESS_HEADER: alice_tok,
                },
                urlencode({"csrf_token": alice_csrf}).encode("utf-8"),
            )
        ).status
        == 403
    )

    # Expired CSRF token -> 403
    now[0] += web.CSRF_TTL_SECONDS + 10.0
    assert (
        app.handle(
            WebRequest(
                "POST",
                "/session/check",
                {
                    "Host": "127.0.0.1:8000",
                    "Origin": "http://127.0.0.1:8000",
                    "Content-Type": "application/x-www-form-urlencoded",
                    ACCESS_HEADER: alice_tok,
                },
                urlencode({"csrf_token": alice_csrf}).encode("utf-8"),
            )
        ).status
        == 403
    )


def test_access_module_does_not_leak_unused_variable():
    assert access.ACCESS_HEADER == "Cf-Access-Jwt-Assertion"

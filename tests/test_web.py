"""Unit tests for `outfit web` startup validation, Access JWT/JWKS auth, and CSRF."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from outfit_agent import cli
from outfit_agent.access import (
    AccessError,
    AccessVerifier,
    AuthRejected,
    Identity,
    JWKSCache,
    load_web_config,
)
from outfit_agent.serve import Request
from outfit_agent.web import CSRFManager, WebApp, WebHandler, WebServer, same_origin_check

TEAM_DOMAIN = "https://myteam.cloudflareaccess.com"
AUD = "aud-tag-12345"
SECRET = "test-secret-key-for-web-app-32bytes"


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_int(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    return _b64u(value.to_bytes(length, "big"))


def _json_b64u(obj: dict) -> str:
    return _b64u(json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8"))


class LocalRSA:
    def __init__(self, kid: str = "kid-1"):
        self.kid = kid
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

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

    def sign(self, claims: dict, *, kid: str | None = None, alg: str = "RS256") -> str:
        header = {"alg": alg, "typ": "JWT", "kid": self.kid if kid is None else kid}
        signing_input = f"{_json_b64u(header)}.{_json_b64u(claims)}".encode("ascii")
        sig = self.private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input.decode('ascii')}.{_b64u(sig)}"


def _claims(
    *,
    email: str | None = "alice@example.com",
    common_name: str | None = None,
    iss: str = TEAM_DOMAIN,
    aud: str | list[str] = AUD,
    exp_offset: int = 300,
    nbf_offset: int | None = -5,
    iat_offset: int = -5,
) -> dict:
    now = int(time.time())
    payload: dict = {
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


def _base_env(**overrides: str | None) -> dict[str, str]:
    env = {
        "APP_ENV": "production",
        "CF_ACCESS_TEAM_DOMAIN": TEAM_DOMAIN,
        "CF_ACCESS_AUD": AUD,
        "ALLOWED_EMAILS": "  ALICE@EXAMPLE.COM , bob@example.com ",
        "ALLOWED_SERVICE_TOKENS": " ci-probe ",
        "APP_SECRET_KEY": SECRET,
    }
    for k, v in overrides.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


@pytest.fixture
def rsa_key() -> LocalRSA:
    return LocalRSA("kid-1")


@pytest.fixture
def make_app(tmp_path: Path, rsa_key: LocalRSA):
    def _build(
        *,
        env: dict[str, str] | None = None,
        keys: list[LocalRSA] | None = None,
        clock=None,
    ):
        cfg = load_web_config(tmp_path, env or _base_env())
        key_list = [rsa_key] if keys is None else keys
        fetches: list[str] = []
        logs: list[str] = []

        def fetcher(url: str) -> dict:
            fetches.append(url)
            return {"keys": [k.jwk() for k in key_list]}

        cache = JWKSCache(
            cfg.jwks_url,
            fetcher=fetcher,
            clock=clock or time.monotonic,
        )
        verifier = AccessVerifier(cfg, jwks_cache=cache, log_fn=logs.append)
        app = WebApp(cfg, verifier=verifier, log_fn=logs.append)
        return app, fetches, logs, key_list

    return _build


# ---- startup validation ------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"CF_ACCESS_TEAM_DOMAIN": ""},
        {"CF_ACCESS_TEAM_DOMAIN": "   "},
        {"CF_ACCESS_AUD": ""},
        {"ALLOWED_EMAILS": ""},
        {"ALLOWED_EMAILS": " ,  "},
        {"APP_SECRET_KEY": ""},
        {"APP_ENV": None, "CF_ACCESS_TEAM_DOMAIN": ""},
        {"APP_ENV": None, "CF_ACCESS_AUD": ""},
        {"APP_ENV": None, "ALLOWED_EMAILS": "   "},
        {"APP_ENV": None, "APP_SECRET_KEY": ""},
        {"APP_ENV": "production", "DEV_AUTH_EMAIL": "alice@example.com"},
        {"APP_ENV": None, "DEV_AUTH_EMAIL": "alice@example.com"},
        {"APP_ENV": "staging", "DEV_AUTH_EMAIL": "alice@example.com"},
        {"APP_ENV": "development", "DEV_AUTH_EMAIL": "", "CF_ACCESS_AUD": ""},
        {"APP_ENV": "development", "DEV_AUTH_EMAIL": "not an email"},
        {"APP_PORT": "not-a-port"},
        {"APP_PORT": "70000"},
    ],
)
def test_startup_fails_closed(tmp_path: Path, overrides: dict[str, str | None]):
    with pytest.raises(AccessError):
        load_web_config(tmp_path, _base_env(**overrides))


def test_dev_mode_enables_local_identity_only_in_development(tmp_path: Path):
    cfg = load_web_config(
        tmp_path,
        _base_env(
            APP_ENV="development",
            DEV_AUTH_EMAIL="  Alice@Example.com ",
            CF_ACCESS_TEAM_DOMAIN="",
            CF_ACCESS_AUD="",
            ALLOWED_EMAILS="",
            APP_SECRET_KEY="",
        ),
    )
    assert cfg.is_dev is True
    assert cfg.dev_auth_email == "alice@example.com"
    assert cfg.secret_key  # ephemeral dev secret generated when unset


def test_team_domain_and_allowlists_normalized(tmp_path: Path):
    cfg = load_web_config(
        tmp_path,
        _base_env(CF_ACCESS_TEAM_DOMAIN="myteam.cloudflareaccess.com/"),
    )
    assert cfg.team_domain == "https://myteam.cloudflareaccess.com"
    assert cfg.jwks_url == "https://myteam.cloudflareaccess.com/cdn-cgi/access/certs"
    assert cfg.allowed_emails == frozenset({"alice@example.com", "bob@example.com"})
    assert cfg.allowed_service_tokens == frozenset({"ci-probe"})


def test_cli_web_fails_closed_on_missing_config(tmp_path: Path, monkeypatch, capsys):
    for key in (
        "APP_ENV",
        "CF_ACCESS_TEAM_DOMAIN",
        "CF_ACCESS_AUD",
        "ALLOWED_EMAILS",
        "APP_SECRET_KEY",
        "ENCRYPTION_KEY",
        "SECRET_KEY",
        "DEV_AUTH_EMAIL",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OUTFIT_HOME", str(tmp_path))
    code = cli.main(["web"])
    err = capsys.readouterr().err
    assert code == 1
    assert "CF_ACCESS_TEAM_DOMAIN" in err


# ---- JWT / JWKS verification and rotation rate-limiting ----------------------------------


def test_jwt_verification_accepts_valid_user_and_service_tokens(make_app, rsa_key: LocalRSA):
    app, _, _, _ = make_app()
    user_tok = rsa_key.sign(_claims(email="Alice@Example.com"))
    res = app.handle(Request("GET", "/", {"Cf-Access-Jwt-Assertion": user_tok, "Host": "x"}))
    assert res.status == 200
    html_text = res.body.decode("utf-8")
    assert "alice@example.com" in html_text
    assert "/cdn-cgi/access/logout" in html_text

    svc_tok = rsa_key.sign(_claims(email=None, common_name="ci-probe"))
    svc_res = app.handle(
        Request("GET", "/health", {"Cf-Access-Jwt-Assertion": svc_tok, "Host": "x"})
    )
    assert svc_res.status == 200
    assert json.loads(svc_res.body) == {"status": "ok"}


def test_jwt_verification_rejects_invalid_tokens_and_logs_only_category(
    make_app, rsa_key: LocalRSA
):
    app, _, logs, _ = make_app()

    # Cookies or claimed-email headers alone must fail with 403.
    res_cookie = app.handle(
        Request("GET", "/", {"Cookie": "CF_Authorization=fake; outfit_session=1", "Host": "x"})
    )
    assert res_cookie.status == 403

    res_spoof = app.handle(
        Request(
            "GET",
            "/?dev_email=alice@example.com",
            {
                "Cf-Access-Authenticated-User-Email": "alice@example.com",
                "X-Forwarded-Email": "alice@example.com",
                "X-Dev-Email": "alice@example.com",
                "Host": "x",
            },
        )
    )
    assert res_spoof.status == 403

    hs_header = _json_b64u({"alg": "HS256", "typ": "JWT", "kid": rsa_key.kid})
    hs_payload = _json_b64u(_claims())
    hs_sig = _b64u(
        hmac.new(b"secret", f"{hs_header}.{hs_payload}".encode(), hashlib.sha256).digest()
    )
    hs256_tok = f"{hs_header}.{hs_payload}.{hs_sig}"

    none_header = _json_b64u({"alg": "none", "typ": "JWT", "kid": rsa_key.kid})
    none_tok = f"{none_header}.{hs_payload}."

    valid_tok = rsa_key.sign(_claims())
    head, body, sig = valid_tok.split(".")
    tampered_tok = f"{head}.{body}.{('A' if sig[0] != 'A' else 'B') + sig[1:]}"

    bad_tokens = [
        rsa_key.sign(_claims(exp_offset=-65)),
        rsa_key.sign(_claims(nbf_offset=65)),
        rsa_key.sign(_claims(iat_offset=65)),
        rsa_key.sign(_claims(aud="wrong-aud")),
        rsa_key.sign(_claims(iss="https://evil.cloudflareaccess.com")),
        rsa_key.sign(_claims(email="mallory@example.com")),
        rsa_key.sign(_claims(email=None, common_name="rogue-service")),
        rsa_key.sign(_claims(email=None, common_name=None)),
        tampered_tok,
        hs256_tok,
        none_tok,
        "not-a-jwt",
    ]
    logs.clear()
    for bad in bad_tokens:
        r = app.handle(Request("GET", "/", {"Cf-Access-Jwt-Assertion": bad, "Host": "x"}))
        assert r.status == 403
        assert bad not in "\n".join(logs)
        assert "mallory@example.com" not in "\n".join(logs)
    assert len(logs) == len(bad_tokens)


def test_time_claim_skew_within_60s_is_accepted(make_app, rsa_key: LocalRSA):
    app, _, _, _ = make_app()
    tok = rsa_key.sign(_claims(exp_offset=-30, nbf_offset=30, iat_offset=30))
    res = app.handle(Request("GET", "/", {"Cf-Access-Jwt-Assertion": tok, "Host": "x"}))
    assert res.status == 200


def test_jwks_caching_rotation_and_rate_limit(make_app, rsa_key: LocalRSA):
    now = [1000.0]
    app, fetches, _, key_list = make_app(clock=lambda: now[0])

    tok1 = rsa_key.sign(_claims())
    assert (
        app.handle(Request("GET", "/", {"Cf-Access-Jwt-Assertion": tok1, "Host": "x"})).status
        == 200
    )
    assert len(fetches) == 1

    # Cached for 1 hour (< 3600s).
    now[0] += 3500.0
    assert (
        app.handle(Request("GET", "/", {"Cf-Access-Jwt-Assertion": tok1, "Host": "x"})).status
        == 200
    )
    assert len(fetches) == 1

    # Rotate key immediately: unknown kid triggers 1 refresh and succeeds.
    rotated = LocalRSA("kid-2")
    key_list.append(rotated)
    tok2 = rotated.sign(_claims())
    assert (
        app.handle(Request("GET", "/", {"Cf-Access-Jwt-Assertion": tok2, "Host": "x"})).status
        == 200
    )
    assert len(fetches) == 2

    # Burst of unknown kids within 60s is rate-limited (no extra fetches).
    unknown = LocalRSA("kid-never")
    bad_tok = unknown.sign(_claims())
    for _ in range(5):
        assert (
            app.handle(
                Request("GET", "/", {"Cf-Access-Jwt-Assertion": bad_tok, "Host": "x"})
            ).status
            == 403
        )
    assert len(fetches) == 2

    # After 60s cooldown, unknown kid refreshes once more.
    now[0] += 61.0
    assert (
        app.handle(Request("GET", "/", {"Cf-Access-Jwt-Assertion": bad_tok, "Host": "x"})).status
        == 403
    )
    assert len(fetches) == 3

    # After 1-hour TTL expires, cache refreshes on next known kid request.
    now[0] += 3601.0
    assert (
        app.handle(Request("GET", "/", {"Cf-Access-Jwt-Assertion": tok2, "Host": "x"})).status
        == 200
    )
    assert len(fetches) == 4


def test_jwks_fetch_failure_fails_closed(tmp_path: Path, rsa_key: LocalRSA):
    cfg = load_web_config(tmp_path, _base_env())

    def failing_fetcher(_url: str) -> dict:
        raise OSError("network down")

    verifier = AccessVerifier(cfg, jwks_cache=JWKSCache(cfg.jwks_url, fetcher=failing_fetcher))
    with pytest.raises(AuthRejected, match="jwks_fetch_failed"):
        verifier.verify({"Cf-Access-Jwt-Assertion": rsa_key.sign(_claims())})


def test_dev_mode_ignores_spoofed_headers_and_query(make_app):
    app, _, _, _ = make_app(
        env=_base_env(
            APP_ENV="development",
            DEV_AUTH_EMAIL="alice@example.com",
            CF_ACCESS_TEAM_DOMAIN="",
            CF_ACCESS_AUD="",
            ALLOWED_EMAILS="",
        )
    )
    res = app.handle(
        Request(
            "GET",
            "/?email=bob@example.com&dev_auth_email=bob@example.com",
            {
                "Host": "127.0.0.1:8000",
                "X-Dev-Email": "bob@example.com",
                "Cf-Access-Authenticated-User-Email": "bob@example.com",
            },
        )
    )
    assert res.status == 200
    body = res.body.decode("utf-8").lower()
    assert "alice@example.com" in body
    assert "bob@example.com" not in body


# ---- route coverage & CSRF protection ----------------------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/"),
        ("GET", "/static/app.css"),
        ("GET", "/health"),
        ("GET", "/healthz"),
        ("GET", "/api/health"),
        ("GET", "/logout"),
        ("GET", "/cdn-cgi/access/logout"),
        ("GET", "/callbacks/google"),
        ("GET", "/media/photo.jpg"),
        ("POST", "/session/note"),
        ("POST", "/unknown"),
    ],
)
def test_every_route_fails_closed_without_access_jwt(make_app, method: str, path: str):
    app, _, _, _ = make_app()
    res = app.handle(Request(method, path, {"Host": "127.0.0.1:8000"}))
    assert res.status == 403


def test_unlisted_user_and_unauth_asset_or_form_post_leak_nothing(make_app, rsa_key: LocalRSA):
    app, _, _, _ = make_app()
    alice_tok = rsa_key.sign(_claims(email="alice@example.com"))
    get_res = app.handle(
        Request("GET", "/", {"Cf-Access-Jwt-Assertion": alice_tok, "Host": "127.0.0.1:8000"})
    )
    html_text = get_res.body.decode("utf-8")
    match = re.search(r"name='csrf_token' value='([^']+)'", html_text)
    assert match is not None

    # Alice saves a private session note.
    save_res = app.handle(
        Request(
            "POST",
            "/session/note",
            {
                "Cf-Access-Jwt-Assertion": alice_tok,
                "Host": "127.0.0.1:8000",
                "Origin": "http://127.0.0.1:8000",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            urlencode({"csrf_token": match.group(1), "note": "Secret Cashmere Coat"}).encode(),
        )
    )
    assert save_res.status == 303

    # Non-allowlisted user gets generic 403 with zero data leak.
    mallory_tok = rsa_key.sign(_claims(email="mallory@example.com"))
    mallory_res = app.handle(
        Request("GET", "/", {"Cf-Access-Jwt-Assertion": mallory_tok, "Host": "127.0.0.1:8000"})
    )
    assert mallory_res.status == 403
    mallory_body = mallory_res.body.decode("utf-8").lower()
    assert "secret cashmere coat" not in mallory_body
    assert "alice@example.com" not in mallory_body

    # Unauthenticated asset and form-action POST are blocked before state change.
    assert "href='/static/app.css'" in html_text or 'href="/static/app.css"' in html_text
    assert app.handle(Request("GET", "/static/app.css", {"Host": "127.0.0.1:8000"})).status == 403
    unauth_post = app.handle(
        Request(
            "POST",
            "/session/note",
            {
                "Host": "127.0.0.1:8000",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            b"note=Intruder",
        )
    )
    assert unauth_post.status == 403
    alice_after = app.handle(
        Request("GET", "/", {"Cf-Access-Jwt-Assertion": alice_tok, "Host": "127.0.0.1:8000"})
    ).body.decode("utf-8")
    assert "Secret Cashmere Coat" in alice_after
    assert "Intruder" not in alice_after


def test_authenticated_routes_and_signout(make_app, rsa_key: LocalRSA):
    app, _, _, _ = make_app()
    tok = rsa_key.sign(_claims())
    hdrs = {"Cf-Access-Jwt-Assertion": tok, "Host": "127.0.0.1:8000"}

    css_res = app.handle(Request("GET", "/static/app.css", hdrs))
    assert css_res.status == 200
    assert "text/css" in dict(css_res.headers)["Content-Type"]

    logout_res = app.handle(Request("GET", "/logout", hdrs))
    assert logout_res.status == 303
    assert dict(logout_res.headers)["Location"] == f"{TEAM_DOMAIN}/cdn-cgi/access/logout"
    cookies = [v for k, v in logout_res.headers if k == "Set-Cookie"]
    assert any("Max-Age=0" in c for c in cookies)


def test_csrf_manager_and_same_origin_checks():
    now = [2000.0]
    csrf = CSRFManager(SECRET, clock=lambda: now[0])
    alice = Identity(email="alice@example.com", subject="alice@example.com")
    bob = Identity(email="bob@example.com", subject="bob@example.com")

    token = csrf.issue(alice)
    assert csrf.verify(token, alice) is True
    assert csrf.verify(token, bob) is False
    assert csrf.verify(token + "x", alice) is False
    assert csrf.verify("", alice) is False

    now[0] += 12 * 3600 + 5
    assert csrf.verify(token, alice) is False

    assert same_origin_check({"Host": "example.com", "Origin": "https://example.com"}) is True
    assert same_origin_check({"Host": "example.com", "Origin": "https://evil.example"}) is False
    assert same_origin_check({"Host": "example.com", "Origin": "null"}) is False
    assert (
        same_origin_check({"Host": "example.com", "Referer": "https://evil.example/form"}) is False
    )


def test_csrf_enforced_on_post_writes(make_app, rsa_key: LocalRSA):
    app, _, _, _ = make_app()
    tok = rsa_key.sign(_claims())
    get_res = app.handle(
        Request("GET", "/", {"Cf-Access-Jwt-Assertion": tok, "Host": "127.0.0.1:8000"})
    )
    html_text = get_res.body.decode("utf-8")
    match = re.search(r"name='csrf_token' value='([^']+)'", html_text)
    assert match is not None
    csrf_tok = match.group(1)

    # Valid same-origin POST with CSRF token succeeds and escapes HTML on render.
    ok_post = app.handle(
        Request(
            "POST",
            "/session/note",
            {
                "Cf-Access-Jwt-Assertion": tok,
                "Host": "127.0.0.1:8000",
                "Origin": "http://127.0.0.1:8000",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            urlencode({"csrf_token": csrf_tok, "note": "<script>alert(1)</script>"}).encode(),
        )
    )
    assert ok_post.status == 303
    after = app.handle(
        Request("GET", "/", {"Cf-Access-Jwt-Assertion": tok, "Host": "127.0.0.1:8000"})
    ).body.decode("utf-8")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in after
    assert "<script>alert(1)</script>" not in after

    # Missing CSRF token -> 403.
    no_csrf = app.handle(
        Request(
            "POST",
            "/session/note",
            {
                "Cf-Access-Jwt-Assertion": tok,
                "Host": "127.0.0.1:8000",
                "Origin": "http://127.0.0.1:8000",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            b"note=pwned",
        )
    )
    assert no_csrf.status == 403

    # Cross-origin Origin even with valid CSRF token -> 403.
    cross_origin = app.handle(
        Request(
            "POST",
            "/session/note",
            {
                "Cf-Access-Jwt-Assertion": tok,
                "Host": "127.0.0.1:8000",
                "Origin": "https://evil.example",
                "X-CSRF-Token": csrf_tok,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            b"note=pwned",
        )
    )
    assert cross_origin.status == 403


def test_live_http_server_enforces_access_and_serves_shell(tmp_path: Path, rsa_key: LocalRSA):
    cfg = load_web_config(tmp_path, _base_env())
    cache = JWKSCache(cfg.jwks_url, fetcher=lambda _u: {"keys": [rsa_key.jwk()]})
    app = WebApp(cfg, verifier=AccessVerifier(cfg, jwks_cache=cache, log_fn=lambda _m: None))
    server = WebServer(("127.0.0.1", 0), WebHandler)
    server.app = app  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_port
        req_unauth = urllib.request.Request(f"http://127.0.0.1:{port}/")
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req_unauth, timeout=5)
        assert err.value.code == 403
        err.value.close()

        req_auth = urllib.request.Request(
            f"http://127.0.0.1:{port}/",
            headers={"Cf-Access-Jwt-Assertion": rsa_key.sign(_claims())},
        )
        with urllib.request.urlopen(req_auth, timeout=5) as resp:
            assert resp.status == 200
            body = resp.read().decode("utf-8")
            assert "alice@example.com" in body
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

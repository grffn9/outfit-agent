"""`outfit web`: startup checks, Cloudflare Access JWT verification, signing-key caching and
rotation, allowlists, route coverage and CSRF. Signing keys come from a fake fetcher and the
app runs in-process through Starlette's TestClient: no sockets, network or LLM calls."""

from __future__ import annotations

import asyncio
import logging
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

from outfit_agent import cli, web
from outfit_agent.access import (
    AccessDenied,
    AccessGuard,
    AccessSettings,
    AccessVerifier,
    Identity,
    SigningKeys,
    parse_jwks,
    team_issuer,
)
from outfit_agent.csrf import CSRFGuard, CSRFTokens

TEAM = "https://testteam.cloudflareaccess.com"
AUD = "aud-123"
ALICE = "alice@example.com"
SECRET = "s" * 40
ORIGIN = "http://testserver"
APP_VARS = (
    "APP_ENV",
    "APP_HOST",
    "APP_PORT",
    "APP_SECRET_KEY",
    "CF_ACCESS_TEAM_DOMAIN",
    "CF_ACCESS_AUD",
    "ALLOWED_EMAILS",
    "ALLOWED_SERVICE_TOKENS",
    "DEV_AUTH_EMAIL",
)


class Key:
    def __init__(self, kid: str):
        self.kid = kid
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def jwk(self) -> dict:
        data = jwt.algorithms.RSAAlgorithm.to_jwk(self.private.public_key(), as_dict=True)
        return {**data, "kid": self.kid, "alg": "RS256", "use": "sig"}

    def sign(self, claims: dict, kid: str | None = None) -> str:
        return jwt.encode(claims, self.private, algorithm="RS256", headers={"kid": kid or self.kid})


@pytest.fixture(scope="module")
def key() -> Key:
    return Key("key-1")


@pytest.fixture(scope="module")
def other_key() -> Key:
    return Key("key-2")


class FakeCerts:
    """Stands in for `<team>/cdn-cgi/access/certs`, counting fetches."""

    def __init__(self, *keys: Key):
        self.keys = list(keys)
        self.urls: list[str] = []
        self.fail = False

    def __call__(self, url: str) -> dict:
        self.urls.append(url)
        if self.fail:
            raise OSError("unreachable")
        return {"keys": [k.jwk() for k in self.keys]}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def claims(email: str | None = ALICE, **overrides) -> dict:
    now = int(time.time())
    out = {"aud": [AUD], "iss": TEAM, "iat": now - 5, "nbf": now - 5, "exp": now + 600}
    if email is not None:
        out["email"] = email
    out.update(overrides)
    return {k: v for k, v in out.items() if v is not None}


def access_settings(**kw) -> AccessSettings:
    return AccessSettings.build(
        kw.get("team", TEAM),
        AUD,
        kw.get("emails", [" ALICE@Example.com ", "bob@example.com"]),
        kw.get("services", ["ci-probe"]),
    )


def make_verifier(certs: FakeCerts, clock: Clock | None = None) -> AccessVerifier:
    settings = access_settings()
    keys = SigningKeys(settings.certs_url, fetch=certs, clock=clock or Clock())
    return AccessVerifier(settings, keys)


def denied(verifier: AccessVerifier, token: str | None) -> str:
    with pytest.raises(AccessDenied) as info:
        verifier.verify(token)
    return info.value.category


# ---- startup -----------------------------------------------------------------------------


def good_env(**overrides) -> dict:
    env = {
        "APP_ENV": "production",
        "APP_SECRET_KEY": SECRET,
        "CF_ACCESS_TEAM_DOMAIN": "testteam.cloudflareaccess.com/",
        "CF_ACCESS_AUD": f" {AUD} ",
        "ALLOWED_EMAILS": f"  {ALICE.upper()} ,\n bob@example.com ",
        "ALLOWED_SERVICE_TOKENS": " ci-probe ",
    }
    env.update(overrides)
    return {k: v for k, v in env.items() if v is not None}


def test_production_settings_are_normalized():
    settings = web.load_settings(good_env())
    assert settings.app_env == "production"
    assert settings.dev_email == ""
    assert settings.access.issuer == TEAM
    assert settings.access.audience == AUD
    assert settings.access.allowed_emails == {ALICE, "bob@example.com"}
    assert settings.access.allowed_services == {"ci-probe"}
    assert settings.logout_url == f"{TEAM}/cdn-cgi/access/logout"
    assert settings.warnings == ()


@pytest.mark.parametrize("app_env", ["production", None, "", " Production "])
@pytest.mark.parametrize("name", ["CF_ACCESS_TEAM_DOMAIN", "CF_ACCESS_AUD", "ALLOWED_EMAILS"])
@pytest.mark.parametrize("value", [None, "", "   ", " , ; "])
def test_startup_fails_closed_without_access_settings(app_env, name, value):
    with pytest.raises(web.WebConfigError, match=name):
        web.load_settings(good_env(APP_ENV=app_env, **{name: value}))


@pytest.mark.parametrize("secret", [None, "", "  ", "too-short"])
def test_startup_needs_a_secret_key_in_production(secret):
    with pytest.raises(web.WebConfigError, match="APP_SECRET_KEY"):
        web.load_settings(good_env(APP_SECRET_KEY=secret))


@pytest.mark.parametrize("app_env", ["production", None, "", "staging"])
def test_dev_identity_is_refused_outside_development(app_env):
    with pytest.raises(web.WebConfigError):
        web.load_settings(good_env(APP_ENV=app_env, DEV_AUTH_EMAIL=ALICE))


def test_unknown_app_env_is_refused():
    with pytest.raises(web.WebConfigError, match="APP_ENV"):
        web.load_settings(good_env(APP_ENV="dev"))


@pytest.mark.parametrize(
    "team", ["http://testteam.cloudflareaccess.com", "https://testteam.cloudflareaccess.com/x"]
)
def test_team_domain_must_be_a_bare_https_host(team):
    with pytest.raises(web.WebConfigError, match="CF_ACCESS_TEAM_DOMAIN"):
        web.load_settings(good_env(CF_ACCESS_TEAM_DOMAIN=team))


@pytest.mark.parametrize(
    "url", ["https://[x", "app.example.com", "https://", "https://app.example.com?x=1"]
)
def test_base_url_must_be_a_web_origin(url):
    with pytest.raises(web.WebConfigError, match="APP_BASE_URL"):
        web.load_settings(good_env(APP_BASE_URL=url))


def test_team_domain_forms():
    assert team_issuer("testteam") == TEAM
    assert team_issuer("TestTeam.CloudflareAccess.com") == TEAM
    assert team_issuer(f"{TEAM}/") == TEAM


def test_development_identity_needs_explicit_development_and_warns():
    env = {"APP_ENV": "development", "DEV_AUTH_EMAIL": " Alice@Example.com "}
    settings = web.load_settings(env)
    assert settings.dev_email == ALICE
    assert settings.access is None
    assert any("Development mode" in w for w in settings.warnings)
    assert any("APP_SECRET_KEY" in w for w in settings.warnings)  # random key, with a warning
    assert len(settings.secret_key) >= web.MIN_SECRET
    assert settings.logout_url == "/cdn-cgi/access/logout"


def test_development_without_dev_identity_still_needs_access():
    with pytest.raises(web.WebConfigError, match="CF_ACCESS_AUD"):
        web.load_settings(good_env(APP_ENV="development", CF_ACCESS_AUD=""))
    assert web.load_settings(good_env(APP_ENV="development")).access is not None


@pytest.fixture
def web_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTFIT_HOME", str(tmp_path))  # no .env from the repo
    for name in APP_VARS:
        monkeypatch.delenv(name, raising=False)
    started = []
    monkeypatch.setattr(web, "run", lambda settings, host, port: started.append((host, port)))
    return started


def test_cli_web_refuses_to_start_without_access(web_env, monkeypatch, capsys):
    monkeypatch.setenv("APP_SECRET_KEY", SECRET)
    assert cli.main(["web"]) == 1
    assert "CF_ACCESS_TEAM_DOMAIN" in capsys.readouterr().err
    assert web_env == []


def test_cli_web_refuses_dev_identity_in_production(web_env, monkeypatch, capsys):
    for name, value in good_env(DEV_AUTH_EMAIL=ALICE).items():
        monkeypatch.setenv(name, value)
    assert cli.main(["web"]) == 1
    assert "DEV_AUTH_EMAIL" in capsys.readouterr().err
    assert web_env == []


def test_cli_web_reads_host_and_port(web_env, monkeypatch):
    for name, value in good_env(APP_HOST="0.0.0.0", APP_PORT="9001").items():
        monkeypatch.setenv(name, value)
    assert cli.main(["web"]) == 0
    assert cli.main(["web", "--host", "127.0.0.1", "--port", "8123"]) == 0
    assert web_env == [("0.0.0.0", 9001), ("127.0.0.1", 8123)]


def test_cli_web_reads_settings_from_dotenv(web_env, tmp_path):
    lines = [f"{k}={v}" for k, v in good_env().items()]
    (tmp_path / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert cli.main(["web"]) == 0
    assert web_env == [("127.0.0.1", 8000)]


def test_run_logs_the_development_warning(monkeypatch, caplog):
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    settings = web.load_settings({"APP_ENV": "development", "DEV_AUTH_EMAIL": ALICE})
    with caplog.at_level(logging.WARNING, logger="outfit_agent.web"):
        web.run(settings, "127.0.0.1", 8000)
    assert "Development mode" in caplog.text


def test_run_serves_the_app_with_the_morning_scheduler_on(monkeypatch, tmp_path):
    import uvicorn

    built, served = [], []
    create_app = web.create_app

    def spy(settings, **kw):
        app = create_app(settings, **kw)
        built.append((app, settings, kw))
        return app

    monkeypatch.setattr(web, "create_app", spy)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: served.append((app, kw)))
    env = {"APP_ENV": "development", "DEV_AUTH_EMAIL": ALICE}
    settings = web.load_settings(env, root=tmp_path)
    web.run(settings, "127.0.0.9", 8123)

    [(app, used, options)] = built
    assert used is settings
    assert options.get("morning_every") == web.MORNING_EVERY
    [(served_app, server)] = served
    assert served_app is app
    assert (server["host"], server["port"]) == ("127.0.0.9", 8123)
    assert server["access_log"] is False
    assert server["server_header"] is False


# ---- JWT verification ----------------------------------------------------------------------


def test_valid_token_gives_the_normalized_email(key):
    verifier = make_verifier(FakeCerts(key))
    identity = verifier.verify(key.sign(claims("  Alice@EXAMPLE.com ")))
    assert identity == Identity(kind="user", email=ALICE)
    assert identity.is_user


def test_audience_may_be_a_string(key):
    verifier = make_verifier(FakeCerts(key))
    assert verifier.verify(key.sign(claims(aud=AUD))).email == ALICE


def test_invalid_tokens_are_refused_by_category(key, other_key):
    verifier = make_verifier(FakeCerts(key))
    now = int(time.time())
    good = key.sign(claims())
    head, payload, sig = good.split(".")
    tampered = f"{head}.{payload}.{('A' if sig[0] != 'A' else 'B') + sig[1:]}"
    hs256 = jwt.encode(claims(), "x" * 32, algorithm="HS256", headers={"kid": key.kid})
    unsigned = jwt.encode(claims(), None, algorithm="none", headers={"kid": key.kid})
    cases = {
        None: "missing_token",
        "": "missing_token",
        "not-a-jwt": "malformed_token",
        "x" * 20000: "malformed_token",
        key.sign(claims(exp=now - 120)): "expired",
        key.sign(claims(nbf=now + 300)): "not_yet_valid",
        key.sign(claims(iat=now + 300)): "not_yet_valid",
        key.sign(claims(aud=["other-aud"])): "bad_audience",
        key.sign(claims(iss="https://evil.cloudflareaccess.com")): "bad_issuer",
        key.sign(claims(iss=f"{TEAM}/")): "bad_issuer",  # exact match only
        key.sign(claims(exp=None)): "missing_claim",
        key.sign(claims(iat=None)): "missing_claim",
        tampered: "bad_signature",
        other_key.sign(claims(), kid=key.kid): "bad_signature",
        hs256: "bad_algorithm",
        unsigned: "bad_algorithm",
        jwt.encode(claims(), key.private, algorithm="RS256"): "missing_kid",
        other_key.sign(claims()): "unknown_kid",
    }
    for token, category in cases.items():
        assert denied(verifier, token) == category, category


def test_time_claims_allow_up_to_sixty_seconds_of_skew(key):
    verifier = make_verifier(FakeCerts(key))
    now = int(time.time())
    assert verifier.verify(key.sign(claims(exp=now - 30))).email == ALICE
    assert verifier.verify(key.sign(claims(nbf=now + 30, iat=now + 30))).email == ALICE
    assert denied(verifier, key.sign(claims(exp=now - 90))) == "expired"
    assert denied(verifier, key.sign(claims(nbf=now + 90))) == "not_yet_valid"


# ---- allowlists --------------------------------------------------------------------------


def test_email_allowlist(key):
    verifier = make_verifier(FakeCerts(key))
    assert verifier.verify(key.sign(claims("BOB@example.com"))).email == "bob@example.com"
    assert denied(verifier, key.sign(claims("mallory@example.com"))) == "email_not_allowed"
    assert denied(verifier, key.sign(claims("alice@example.com.evil"))) == "email_not_allowed"


def test_service_tokens_need_their_common_name_listed(key):
    verifier = make_verifier(FakeCerts(key))
    identity = verifier.verify(key.sign(claims(None, common_name=" CI-Probe ", sub="")))
    assert identity.kind == "service" and not identity.is_user
    assert identity.key == "service:CI-Probe"
    rogue = key.sign(claims(None, common_name="untrusted-bot"))
    assert denied(verifier, rogue) == "service_not_allowed"
    assert denied(verifier, key.sign(claims(None))) == "no_identity"
    # A listed common_name can't vouch for an email that isn't listed.
    mixed = key.sign(claims("mallory@example.com", common_name="ci-probe"))
    assert denied(verifier, mixed) == "email_not_allowed"


# ---- signing keys: caching, rotation and refresh limits ----------------------------------


def test_signing_keys_are_cached_for_an_hour(key):
    certs, clock = FakeCerts(key), Clock()
    verifier = make_verifier(certs, clock)
    token = key.sign(claims())
    for _ in range(5):
        verifier.verify(token)
    assert certs.urls == [f"{TEAM}/cdn-cgi/access/certs"]
    clock.now += 3599
    verifier.verify(token)
    assert len(certs.urls) == 1
    clock.now += 1
    verifier.verify(token)
    assert len(certs.urls) == 2


def test_rotated_key_refreshes_once_and_unknown_kids_are_rate_limited(key, other_key):
    certs, clock = FakeCerts(key), Clock()
    verifier = make_verifier(certs, clock)
    verifier.verify(key.sign(claims()))
    assert len(certs.urls) == 1

    certs.keys = [key, other_key]  # Cloudflare publishes a new key
    clock.now += 1
    assert verifier.verify(other_key.sign(claims())).email == ALICE
    assert len(certs.urls) == 2

    stranger = Key("never-published")
    for _ in range(10):
        clock.now += 1
        assert denied(verifier, stranger.sign(claims())) == "unknown_kid"
    assert len(certs.urls) == 2  # no refresh within a minute of the last one

    clock.now += 60
    assert denied(verifier, stranger.sign(claims())) == "unknown_kid"
    assert len(certs.urls) == 3  # one more after a minute...
    assert denied(verifier, stranger.sign(claims())) == "unknown_kid"
    assert len(certs.urls) == 3  # ...and not again right away
    assert verifier.verify(other_key.sign(claims())).email == ALICE  # known keys still work


def test_unreachable_certs_fail_closed_and_retry_at_most_once_a_minute(key):
    certs, clock = FakeCerts(key), Clock()
    certs.fail = True
    verifier = make_verifier(certs, clock)
    token = key.sign(claims())
    for _ in range(5):
        assert denied(verifier, token) == "unknown_kid"
    assert len(certs.urls) == 1
    clock.now += 60
    certs.fail = False
    assert verifier.verify(token).email == ALICE
    assert len(certs.urls) == 2

    certs.fail = True
    clock.now += 3600  # keys expire and Cloudflare is down: stale keys are not used
    assert denied(verifier, token) == "unknown_kid"
    clock.now += 10
    assert denied(verifier, token) == "unknown_kid"
    assert len(certs.urls) == 3


def test_jwks_parsing_keeps_only_rs256_signing_keys(key, other_key):
    doc = {
        "keys": [
            key.jwk(),
            {**other_key.jwk(), "alg": "RS512"},
            {**other_key.jwk(), "kid": "enc", "use": "enc"},
            {"kty": "EC", "kid": "ec", "crv": "P-256", "x": "AA", "y": "AA"},
            {**other_key.jwk(), "kid": ""},
            "junk",
        ],
        "public_cert": {"kid": key.kid, "cert": "PEM"},
    }
    assert set(parse_jwks(doc)) == {key.kid}
    assert parse_jwks({"keys": "nope"}) == {}
    assert parse_jwks([]) == {}


# ---- the app: every route behind Access ----------------------------------------------------


@pytest.fixture
def certs(key) -> FakeCerts:
    return FakeCerts(key)


@pytest.fixture
def client(certs) -> TestClient:
    settings = web.load_settings(good_env())
    keys = SigningKeys(settings.access.certs_url, fetch=certs)
    app = web.create_app(settings, AccessVerifier(settings.access, keys))
    return TestClient(app, base_url=ORIGIN, follow_redirects=False)


def as_user(key: Key, email: str = ALICE) -> dict:
    return {"Cf-Access-Jwt-Assertion": key.sign(claims(email))}


ROUTES = [
    ("GET", "/"),
    ("GET", "/health"),
    ("GET", "/static/app.css"),
    ("GET", "/static/fonts/archivo.woff2"),
    ("GET", "/cdn-cgi/access/logout"),
    ("GET", "/no-such-page"),
    ("GET", "/oauth/google/callback?code=abc"),
    ("GET", "/photos/TOP-001.jpg"),
    ("POST", "/signout"),
    ("POST", "/"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_needs_a_verified_identity(client, key, method, path, caplog):
    spoofed = {
        "Cf-Access-Authenticated-User-Email": ALICE,
        "X-Forwarded-Email": ALICE,
        "Origin": ORIGIN,
    }
    cookie = {"Cookie": f"CF_Authorization={key.sign(claims())}"}
    bad = {"Cf-Access-Jwt-Assertion": key.sign(claims("mallory@example.com"))}
    with caplog.at_level(logging.WARNING, logger="outfit_agent.access"):
        for headers in ({}, spoofed, cookie, bad):
            res = client.request(method, path, headers=headers)
            assert res.status_code == 403
            assert "alice" not in res.text.lower()
            assert res.text == client.get("/").text  # the same generic page every time
    assert "missing_token" in caplog.text and "email_not_allowed" in caplog.text
    assert cookie["Cookie"].split("=", 1)[1] not in caplog.text
    assert bad["Cf-Access-Jwt-Assertion"] not in caplog.text


def test_landing_page_shows_the_verified_email_and_sign_out(client, key):
    res = client.get("/", headers=as_user(key, " Alice@Example.COM"))
    assert res.status_code == 200
    page = res.text
    assert ALICE in page
    assert f'href="{TEAM}/cdn-cgi/access/logout"' in page
    assert '<meta name="viewport"' in page
    assert '<meta name="csrf-token"' in page and 'name="csrf_token"' in page
    assert res.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in res.headers["content-security-policy"]


def test_signed_in_routes(client, key):
    headers = as_user(key)
    assert client.get("/health", headers=headers).json() == {"status": "ok"}
    css = client.get("/static/app.css", headers=headers)
    assert css.status_code == 200 and "text/css" in css.headers["content-type"]
    assert client.get("/no-such-page", headers=headers).status_code == 404
    out = client.get("/cdn-cgi/access/logout", headers=headers)
    assert out.status_code == 303
    assert out.headers["location"] == f"{TEAM}/cdn-cgi/access/logout"


def test_service_token_reaches_health_but_not_user_pages(client, key):
    headers = {"Cf-Access-Jwt-Assertion": key.sign(claims(None, common_name="ci-probe"))}
    assert client.get("/health", headers=headers).status_code == 200
    assert client.get("/", headers=headers).status_code == 403


def test_identity_is_passed_downstream_only_after_verification(key, certs):
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope["state"]["identity"])
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    settings = access_settings()
    verifier = AccessVerifier(settings, SigningKeys(settings.certs_url, fetch=certs))
    test = TestClient(AccessGuard(inner, verifier=verifier))
    assert test.get("/", headers=as_user(key)).status_code == 204
    assert test.get("/").status_code == 403
    assert seen == [Identity(kind="user", email=ALICE)]


def test_every_page_links_to_the_bug_report_form(client, key):
    link = (
        '<a href="https://apps.griffinmunhall.com/report?app=outfit-agent" '
        'target="_blank" rel="noopener">Report a bug</a>'
    )
    for path in ("/", "/settings"):
        res = client.get(path, headers=as_user(key, ALICE))
        assert res.status_code == 200
        assert link in res.text


def test_dev_identity_ignores_request_input(caplog):
    settings = web.load_settings({"APP_ENV": "development", "DEV_AUTH_EMAIL": ALICE})
    test = TestClient(web.create_app(settings), base_url=ORIGIN)
    res = test.get(
        "/?email=bob@example.com&dev_auth_email=bob@example.com",
        headers={
            "X-Dev-Email": "bob@example.com",
            "Cf-Access-Authenticated-User-Email": "bob@example.com",
            "Cf-Access-Jwt-Assertion": "junk",
        },
    )
    assert res.status_code == 200
    assert ALICE in res.text and "bob@example.com" not in res.text
    assert "Development mode" in res.text
    assert 'href="/cdn-cgi/access/logout"' in res.text
    assert test.get("/cdn-cgi/access/logout").status_code == 200


# ---- CSRF ----------------------------------------------------------------------------------


def csrf_token(client: TestClient, headers: dict) -> str:
    page = client.get("/", headers=headers).text
    return page.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]


def test_signout_with_token_and_same_origin(client, key):
    headers = as_user(key)
    token = csrf_token(client, headers)
    res = client.post("/signout", data={"csrf_token": token}, headers={**headers, "Origin": ORIGIN})
    assert res.status_code == 303
    assert res.headers["location"] == f"{TEAM}/cdn-cgi/access/logout"
    assert "CF_Authorization=" in res.headers["set-cookie"]
    assert "Max-Age=0" in res.headers["set-cookie"]


def test_forged_or_tokenless_posts_are_refused(client, key, caplog):
    headers = as_user(key)
    token = csrf_token(client, headers)
    bob_token = csrf_token(client, as_user(key, "bob@example.com"))
    evil = {"Origin": "https://evil.example", "Referer": "https://evil.example/attack"}
    attempts = [
        ({"Origin": ORIGIN}, {}),  # no token
        ({"Origin": ORIGIN}, {"csrf_token": "123.abc.def"}),  # made-up token
        ({"Origin": ORIGIN}, {"csrf_token": bob_token}),  # another user's token
        (evil, {"csrf_token": token}),  # right token, wrong site
        ({"Origin": "null"}, {"csrf_token": token}),
        ({"Origin": "http://testserver.evil.example"}, {"csrf_token": token}),
        ({"Origin": "https://testserver"}, {"csrf_token": token}),  # scheme differs
        ({}, {"csrf_token": token}),  # neither Origin nor Referer
        ({"Referer": "https://evil.example/x"}, {"csrf_token": token}),
    ]
    with caplog.at_level(logging.WARNING, logger="outfit_agent.csrf"):
        for extra, form in attempts:
            res = client.post("/signout", data=form, headers={**headers, **extra})
            assert res.status_code == 403, (extra, form)
    assert "cross_origin" in caplog.text and "missing_token" in caplog.text
    assert token not in caplog.text


@pytest.mark.parametrize("as_header", [False, True])
def test_odd_csrf_tokens_are_refused_and_logged(client, key, caplog, as_header):
    headers = {**as_user(key), "Origin": ORIGIN}
    issued, nonce, mac = csrf_token(client, headers).split(".")
    odd = [
        "\u00b2.a.b",
        f"{issued}.{nonce}.{mac[:-1]}\u00e9",
        f"{issued}.{nonce}\u00e9.{mac}",
        f"{'9' * 400}.a.b",  # too big for a float
        f"{'9' * 5000}.a.b",  # more digits than int() reads
    ]
    for token in odd:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="outfit_agent.csrf"):
            if as_header:
                res = client.post(
                    "/signout", headers={**headers, "X-CSRF-Token": token.encode("latin-1")}
                )
            else:
                res = client.post("/signout", data={"csrf_token": token}, headers=headers)
        assert res.status_code == 403, token[:40]
        assert "bad_token" in caplog.text
        assert token not in caplog.text


def test_csrf_accepts_header_referer_multipart_and_forwarded_https(client, key):
    headers = as_user(key)
    token = csrf_token(client, headers)
    ok = [
        client.post("/signout", headers={**headers, "Origin": ORIGIN, "X-CSRF-Token": token}),
        client.post(
            "/signout", data={"csrf_token": token}, headers={**headers, "Referer": f"{ORIGIN}/"}
        ),
        client.post(
            "/signout",
            data={"csrf_token": token},
            files={"photo": ("a.jpg", b"\xff\xd8", "image/jpeg")},
            headers={**headers, "Origin": ORIGIN},
        ),
        client.post(
            "/signout",
            data={"csrf_token": token},
            headers={**headers, "Origin": "https://testserver", "X-Forwarded-Proto": "https"},
        ),
    ]
    assert [r.status_code for r in ok] == [303, 303, 303, 303]


def test_oversized_post_is_refused(key, certs):
    settings = web.load_settings(good_env())
    app = web.create_app(settings, AccessVerifier(settings.access, SigningKeys("x", fetch=certs)))
    guard = app.app  # AccessGuard -> CSRFGuard
    guard.max_body = 10
    test = TestClient(app, base_url=ORIGIN)
    res = test.post("/signout", content=b"csrf_token=" + b"x" * 50, headers={
        **as_user(key),
        "Origin": ORIGIN,
        "Content-Type": "application/x-www-form-urlencoded",
    })  # fmt: skip
    assert res.status_code == 413

    # A valid header token doesn't lift the cap: the body is still read only up to max_body.
    guard.max_body = 10_000
    token = csrf_token(test, as_user(key))
    with_header = test.post("/signout", content=b"x" * 20_000, headers={
        **as_user(key),
        "Origin": ORIGIN,
        "X-CSRF-Token": token,
        "Content-Type": "application/octet-stream",
    })  # fmt: skip
    assert with_header.status_code == 413
    small = test.post("/signout", content=b"x" * 100, headers={
        **as_user(key), "Origin": ORIGIN, "X-CSRF-Token": token,
    }, follow_redirects=False)  # fmt: skip
    assert small.status_code == 303


def post_through_guard(
    messages: list[dict], header_token: bool = False, max_body: int = 1000
) -> tuple[list[bytes], list[dict]]:
    """POST a form as raw ASGI messages; returns the bodies the app saw and what was sent back.
    `TOKEN` in a chunk stands for a valid CSRF token."""
    tokens = CSRFTokens(SECRET)
    identity = Identity("user", ALICE)
    token = tokens.issue(identity).encode()
    incoming = [
        {**m, "body": m["body"].replace(b"TOKEN", token)} if "body" in m else m for m in messages
    ]
    bodies: list[bytes] = []
    sent: list[dict] = []

    async def receive():
        return incoming.pop(0) if incoming else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async def inner(scope, receive, send):
        bodies.append((await receive())["body"].replace(token, b"TOKEN"))
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    headers = [
        (b"host", b"testserver"),
        (b"origin", ORIGIN.encode()),
        (b"content-type", b"application/x-www-form-urlencoded"),
    ]
    if header_token:
        headers.append((b"x-csrf-token", token))
    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "path": "/settings",
        "query_string": b"",
        "headers": headers,
        "state": {"identity": identity},
    }
    asyncio.run(CSRFGuard(inner, tokens, max_body=max_body)(scope, receive, send))
    return bodies, sent


def chunk(body: bytes, more: bool = True) -> dict:
    return {"type": "http.request", "body": body, "more_body": more}


@pytest.mark.parametrize("header_token", [False, True])
@pytest.mark.parametrize("chunks", [[], [chunk(b"csrf_token=TOKEN&location=Bos")]])
def test_post_cut_off_by_a_disconnect_never_reaches_the_app(chunks, header_token, caplog):
    with caplog.at_level(logging.INFO, logger="outfit_agent.csrf"):
        bodies, sent = post_through_guard([*chunks, {"type": "http.disconnect"}], header_token)
    assert bodies == []
    assert sent == []  # nobody is left to answer
    assert "client disconnected" in caplog.text and "Bos" not in caplog.text


def test_complete_chunked_post_reaches_the_app_whole():
    bodies, sent = post_through_guard(
        [chunk(b"csrf_token=TOKEN&location=Bos"), chunk(b"ton"), chunk(b"", more=False)]
    )
    assert bodies == [b"csrf_token=TOKEN&location=Boston"]
    assert sent[0]["status"] == 204


def test_oversized_chunked_post_is_refused_before_it_ends():
    bodies, sent = post_through_guard([chunk(b"x" * 8), chunk(b"x" * 8)], max_body=10)
    assert bodies == []
    assert sent[0]["status"] == 413


def test_csrf_tokens_expire_and_are_bound_to_the_identity():
    clock = Clock()
    tokens = CSRFTokens(SECRET, max_age=3600, clock=clock)
    alice, bob = Identity("user", ALICE), Identity("user", "bob@example.com")
    token = tokens.issue(alice)
    assert tokens.valid(token, alice)
    assert not tokens.valid(token, bob)
    assert not CSRFTokens("t" * 40, clock=clock).valid(token, alice)  # other secret
    assert not tokens.valid(token + "x", alice)
    assert not tokens.valid("", alice) and not tokens.valid(None, alice)
    clock.now += 3601
    assert not tokens.valid(token, alice)

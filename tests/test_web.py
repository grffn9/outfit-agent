"""Unit tests for `outfit web` routing, Access auth gating, CSRF protection, and CLI."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlencode

import pytest

from outfit_agent import cli, web
from outfit_agent.access import AccessConfig, AccessVerifier, StartupConfigError
from outfit_agent.config import Config
from outfit_agent.serve import Request
from outfit_agent.web import CSRFProtector, WebApp, WebConfig
from tests.test_access import AUD, SECRET, TEAM_DOMAIN, _claims, _RSAKey


def _make_config(tmp_path: Path) -> Config:
    return Config(
        root=tmp_path,
        data=tmp_path / "data",
        zip="10001",
        country="US",
        calendars=[],
        llm="copilot",
        profile="",
        day_hours=(7, 22),
        ntfy_topic="",
        ntfy_server="https://ntfy.sh",
    )


def _make_app(tmp_path: Path, *, dev: bool = False):
    key = _RSAKey("k1")
    if dev:
        env = {
            "APP_ENV": "development",
            "DEV_AUTH_EMAIL": "alice@example.com",
            "APP_SECRET_KEY": SECRET,
        }
    else:
        env = {
            "APP_ENV": "production",
            "APP_SECRET_KEY": SECRET,
            "CF_ACCESS_TEAM_DOMAIN": TEAM_DOMAIN,
            "CF_ACCESS_AUD": AUD,
            "ALLOWED_EMAILS": "alice@example.com, bob@example.com",
            "ALLOWED_SERVICE_TOKENS": "ci-probe",
        }
    wcfg = WebConfig.from_env(_make_config(tmp_path), env)
    verifier = AccessVerifier(wcfg.access, fetcher=lambda _u: {"keys": [key.jwk()]})
    logs: list[str] = []
    app = WebApp(wcfg, verifier=verifier, log_stderr=logs.append)
    return app, key, logs


def _extract_csrf(html_body: bytes) -> str:
    text = html_body.decode("utf-8")
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', text)
    assert m is not None, "Expected hidden csrf_token input in landing page form"
    return m.group(1)


def test_web_config_reads_host_port_and_data_dir(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    wcfg = WebConfig.from_env(
        cfg,
        {
            "APP_ENV": "production",
            "APP_SECRET_KEY": SECRET,
            "CF_ACCESS_TEAM_DOMAIN": TEAM_DOMAIN,
            "CF_ACCESS_AUD": AUD,
            "ALLOWED_EMAILS": "alice@example.com",
            "APP_HOST": "0.0.0.0",
            "APP_PORT": "9090",
            "OUTFIT_WEB_DATA": "custom/web",
        },
    )
    assert wcfg.host == "0.0.0.0"
    assert wcfg.port == 9090
    assert wcfg.data_dir == tmp_path / "custom" / "web"

    with pytest.raises(StartupConfigError):
        WebConfig.from_env(
            cfg,
            {
                "APP_ENV": "production",
                "APP_SECRET_KEY": SECRET,
                "CF_ACCESS_TEAM_DOMAIN": TEAM_DOMAIN,
                "CF_ACCESS_AUD": AUD,
                "ALLOWED_EMAILS": "alice@example.com",
                "APP_PORT": "not-a-port",
            },
        )


def test_every_route_is_guarded_by_access_auth(tmp_path: Path) -> None:
    app, key, logs = _make_app(tmp_path)
    routes = [
        ("GET", "/"),
        ("GET", "/static/style.css"),
        ("GET", "/health"),
        ("GET", "/healthz"),
        ("GET", "/api/health"),
        ("GET", "/logout"),
        ("GET", "/auth/google/callback?code=abc"),
        ("GET", "/media/TOP-001.jpg"),
        ("POST", "/workspace/note"),
    ]
    for method, path in routes:
        res = app.handle(Request(method, path, {"Host": "app.example.com"}))
        assert res.status == 403, f"Unauthenticated {method} {path} returned {res.status}"
        assert "alice@example.com" not in res.body.decode("utf-8").lower()
    assert len(logs) == len(routes)
    assert all("missing_assertion" in entry for entry in logs)

    # Auth failure logs never contain raw JWTs or query strings.
    bad_tok = key.sign(_claims(email="mallory@example.com"))
    logs.clear()
    res = app.handle(
        Request(
            "GET",
            "/?secret_query=leaked",
            {"Host": "app.example.com", "Cf-Access-Jwt-Assertion": bad_tok},
        )
    )
    assert res.status == 403
    assert len(logs) == 1
    assert bad_tok not in logs[0]
    assert "secret_query" not in logs[0]
    assert "mallory@example.com" not in logs[0]
    assert "email_not_allowed" in logs[0]
    assert logs == ["email_not_allowed"]


def test_authenticated_landing_assets_health_and_logout(tmp_path: Path) -> None:
    app, key, _ = _make_app(tmp_path)
    alice_tok = key.sign(_claims(email="alice@example.com"))
    headers = {"Host": "app.example.com", "Cf-Access-Jwt-Assertion": alice_tok}

    home = app.handle(Request("GET", "/", headers))
    assert home.status == 200
    html = home.body.decode("utf-8")
    assert "alice@example.com" in html
    assert "/cdn-cgi/access/logout" in html
    assert "/static/style.css" in html
    assert 'name="viewport"' in html

    css = app.handle(Request("GET", "/static/style.css", headers))
    assert css.status == 200
    assert dict(css.headers)["Content-Type"].startswith("text/css")

    svc_tok = key.sign(_claims(email=None, common_name="ci-probe"))
    svc_headers = {"Host": "app.example.com", "Cf-Access-Jwt-Assertion": svc_tok}
    for health_path in ("/health", "/healthz", "/api/health"):
        res = app.handle(Request("GET", health_path, svc_headers))
        assert res.status == 200
        assert b'"ok"' in res.body

    logout = app.handle(Request("GET", "/logout", headers))
    assert logout.status == 303
    assert dict(logout.headers)["Location"] == f"{TEAM_DOMAIN}/cdn-cgi/access/logout"


def test_csrf_protection_enforces_token_origin_and_identity_binding(tmp_path: Path) -> None:
    app, key, _ = _make_app(tmp_path)
    alice_tok = key.sign(_claims(email="alice@example.com"))
    bob_tok = key.sign(_claims(email="bob@example.com"))
    alice_headers = {"Host": "app.example.com", "Cf-Access-Jwt-Assertion": alice_tok}

    home = app.handle(Request("GET", "/", alice_headers))
    csrf_tok = _extract_csrf(home.body)

    # Valid same-origin POST succeeds.
    ok_post = app.handle(
        Request(
            "POST",
            "/workspace/note",
            {
                **alice_headers,
                "Origin": "https://app.example.com",
                "Referer": "https://app.example.com/",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            urlencode({"csrf_token": csrf_tok, "note": "Weekend trip"}).encode("utf-8"),
        )
    )
    assert ok_post.status == 303
    assert dict(ok_post.headers)["Location"] == "/?saved=1"

    # Alice sees her note; Bob does not.
    alice_after = app.handle(Request("GET", "/", alice_headers)).body.decode("utf-8")
    assert "Weekend trip" in alice_after
    bob_home = app.handle(
        Request("GET", "/", {"Host": "app.example.com", "Cf-Access-Jwt-Assertion": bob_tok})
    ).body.decode("utf-8")
    assert "Weekend trip" not in bob_home

    outsider = app.handle(
        Request(
            "GET",
            "/",
            {
                **alice_headers,
                "Cf-Access-Jwt-Assertion": key.sign(_claims(email="outsider@example.com")),
            },
        )
    )
    assert outsider.status == 403
    assert outsider.body == app.handle(Request("GET", "/", {})).body
    assert b"Weekend trip" not in outsider.body
    assert b"alice@example.com" not in outsider.body

    # Missing CSRF token -> 403
    missing = app.handle(
        Request(
            "POST",
            "/workspace/note",
            {
                **alice_headers,
                "Origin": "https://app.example.com",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            b"note=Injected",
        )
    )
    assert missing.status == 403

    # Hostile Origin -> 403 even with valid CSRF token
    cross_origin = app.handle(
        Request(
            "POST",
            "/workspace/note",
            {
                **alice_headers,
                "Origin": "https://evil.example",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            urlencode({"csrf_token": csrf_tok, "note": "Evil"}).encode("utf-8"),
        )
    )
    assert cross_origin.status == 403

    # Origin: null -> 403
    null_origin = app.handle(
        Request(
            "POST",
            "/workspace/note",
            {
                **alice_headers,
                "Origin": "null",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            urlencode({"csrf_token": csrf_tok, "note": "NullOrigin"}).encode("utf-8"),
        )
    )
    assert null_origin.status == 403

    # Hostile Referer -> 403
    bad_referer = app.handle(
        Request(
            "POST",
            "/workspace/note",
            {
                **alice_headers,
                "Referer": "https://evil.example/form",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            urlencode({"csrf_token": csrf_tok, "note": "BadRef"}).encode("utf-8"),
        )
    )
    assert bad_referer.status == 403

    # Bob cannot use Alice's CSRF token -> 403
    bob_replay = app.handle(
        Request(
            "POST",
            "/workspace/note",
            {
                "Host": "app.example.com",
                "Cf-Access-Jwt-Assertion": bob_tok,
                "Origin": "https://app.example.com",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            urlencode({"csrf_token": csrf_tok, "note": "Replay"}).encode("utf-8"),
        )
    )
    assert bob_replay.status == 403


def test_csrf_protector_expiry() -> None:
    now = 1_700_000_000.0
    cfg = AccessConfig.from_env({"APP_ENV": "development", "DEV_AUTH_EMAIL": "alice@example.com"})
    ident = AccessVerifier(cfg).authenticate({})
    csrf = CSRFProtector(cfg.app_secret, clock=lambda: now, ttl_seconds=60)
    tok = csrf.issue(ident)
    assert csrf.verify(tok, ident)
    now += 61.0
    assert not csrf.verify(tok, ident)


@pytest.mark.parametrize("browser_header", ["Origin", "Referer"])
def test_write_requires_matching_public_scheme_and_port(
    tmp_path: Path, browser_header: str
) -> None:
    app, key, logs = _make_app(tmp_path)
    headers = {
        "Host": "app.example.com:443",
        "Cf-Access-Jwt-Assertion": key.sign(_claims()),
    }
    token = _extract_csrf(app.handle(Request("GET", "/", headers)).body)
    for source, status in [
        ("https://app.example.com", 303),
        ("https://app.example.com:8443", 403),
        ("http://app.example.com:443", 403),
    ]:
        req = Request(
            "POST",
            "/workspace/note",
            {**headers, browser_header: source, "X-CSRF-Token": token, "X-Forwarded-Proto": "http"},
        )
        assert app.handle(req).status == status
    assert logs == ["origin_mismatch", "origin_mismatch"]


def test_local_multipart_write_and_malformed_token(tmp_path: Path) -> None:
    app, _, logs = _make_app(tmp_path, dev=True)
    headers = {
        "Host": "localhost:8000",
        "Origin": "http://localhost:8000",
        "Content-Type": 'multipart/form-data; boundary="WebFormBoundary"',
    }
    token = _extract_csrf(app.handle(Request("GET", "/", headers)).body)
    post = Request(
        "POST",
        "/workspace/note",
        headers,
        (
            '--WebFormBoundary\r\nContent-Disposition: form-data; name="csrf_token"\r\n\r\n'
            f"{token}\r\n"
            '--WebFormBoundary\r\nContent-Disposition: form-data; name="note"\r\n\r\n'
            "Saved using multipart\r\n--WebFormBoundary--\r\n"
        ).encode(),
    )
    assert app.handle(post).status == 303
    assert b"Saved using multipart" in app.handle(Request("GET", "/", headers)).body
    malformed = token[:-1] + "\u00e9"
    res = app.handle(Request("POST", "/private-path", {**headers, "X-CSRF-Token": malformed}))
    assert res.status == 403
    assert logs == ["invalid_csrf_token"]


def test_dev_mode_banner_and_cli_fail_closed(tmp_path: Path, monkeypatch, capsys) -> None:
    app, _, _ = _make_app(tmp_path, dev=True)
    res = app.handle(
        Request(
            "GET",
            "/?email=bob@example.com",
            {"Host": "127.0.0.1:8000", "X-Dev-Email": "bob@example.com"},
        )
    )
    assert res.status == 200
    body = res.body.decode("utf-8").lower()
    assert "alice@example.com" in body
    assert "bob@example.com" not in body
    assert "development" in body

    for key in (
        "APP_ENV",
        "CF_ACCESS_TEAM_DOMAIN",
        "CF_ACCESS_AUD",
        "ALLOWED_EMAILS",
        "APP_SECRET_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OUTFIT_HOME", str(tmp_path))
    code = cli.main(["web"])
    captured = capsys.readouterr()
    assert code == 1
    assert "error:" in captured.err


def test_run_web_emits_dev_warning_without_starting_socket(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    wcfg = WebConfig.from_env(
        _make_config(tmp_path),
        {"APP_ENV": "development", "DEV_AUTH_EMAIL": "alice@example.com", "APP_SECRET_KEY": SECRET},
    )

    class _FakeServer:
        def __init__(self, addr, handler):
            self.server_port = 8123

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr(web, "WebServer", _FakeServer)
    with pytest.raises(KeyboardInterrupt):
        web.run_web(wcfg)
    captured = capsys.readouterr()
    assert "warning:" in captured.err.lower()
    assert "development" in captured.err.lower()


def test_web_handler_enforces_access_and_oversize_over_http(tmp_path: Path) -> None:
    import socket
    import threading
    from types import SimpleNamespace

    app, key, logs = _make_app(tmp_path)
    alice_tok = key.sign(_claims(email="alice@example.com"))

    def send_raw(raw_req: bytes) -> bytes:
        server_sock, client_sock = socket.socketpair()
        server_obj = SimpleNamespace(app=app)

        def serve_one() -> None:
            try:
                web.WebHandler(server_sock, ("127.0.0.1", 50000), server_obj)
            finally:
                server_sock.close()

        t = threading.Thread(target=serve_one)
        t.start()
        try:
            client_sock.settimeout(5)
            client_sock.sendall(raw_req)
            chunks = []
            while chunk := client_sock.recv(4096):
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            client_sock.close()
            t.join(timeout=2)

    unauth_oversize = send_raw(
        b"POST /workspace/note HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 9999999\r\n"
        b"Connection: close\r\n\r\n"
    )
    assert unauth_oversize.startswith(b"HTTP/1.0 403 ") or unauth_oversize.startswith(
        b"HTTP/1.1 403 "
    )

    auth_oversize = send_raw(
        f"POST /workspace/note HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        f"Cf-Access-Jwt-Assertion: {alice_tok}\r\n"
        f"Content-Length: 9999999\r\nConnection: close\r\n\r\n".encode("ascii")
    )
    assert auth_oversize.startswith(b"HTTP/1.0 413 ") or auth_oversize.startswith(b"HTTP/1.1 413 ")

    invalid_length = (
        b"POST /private-value HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: invalid\r\n"
    )
    denied = send_raw(invalid_length + b"\r\n")
    assert denied.startswith(b"HTTP/1.0 403 ")
    assert denied.partition(b"\r\n\r\n")[2] == unauth_oversize.partition(b"\r\n\r\n")[2]
    assert logs == ["missing_assertion", "missing_assertion"]
    authenticated = send_raw(
        invalid_length + f"Cf-Access-Jwt-Assertion: {alice_tok}\r\n\r\n".encode("ascii")
    )
    assert authenticated.startswith(b"HTTP/1.0 400 ")

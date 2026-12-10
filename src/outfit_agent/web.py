"""CSRF-protected web shell server guarded on every route by Cloudflare Access."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .access import AccessError, AccessVerifier, AuthRejected, Identity, WebConfig
from .serve import Request, Response, e, parse_form, parse_multipart

MAX_WEB_BODY = 64 * 1024
MAX_NOTE_CHARS = 500
CSRF_TTL_SECONDS = 12 * 3600
CSRF_FUTURE_SKEW_SECONDS = 60

WEB_CSS = """
:root {
  color-scheme: light dark;
  --bg: #f8fafc;
  --surface: #ffffff;
  --text: #0f172a;
  --muted: #475569;
  --line: #cbd5e1;
  --accent: #1d4ed8;
  --accent-text: #ffffff;
  --warn-bg: #fef3c7;
  --warn-text: #92400e;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0f172a;
    --surface: #1e293b;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --line: #334155;
    --accent: #3b82f6;
    --accent-text: #ffffff;
    --warn-bg: #451a03;
    --warn-text: #fde68a;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font: 16px/1.5 system-ui, -apple-system, sans-serif;
}
header {
  border-bottom: 1px solid var(--line);
  background: var(--surface);
}
.header-inner {
  max-width: 56rem;
  margin: 0 auto;
  padding: 0.9rem 1rem;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
}
.brand {
  font-weight: 700;
  font-size: 1.1rem;
  text-decoration: none;
  color: inherit;
}
.identity-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.75rem;
  font-size: 0.95rem;
}
.user-pill {
  color: var(--muted);
}
.dev-badge {
  background: var(--warn-bg);
  color: var(--warn-text);
  padding: 0.15rem 0.5rem;
  border-radius: 999px;
  font-size: 0.8rem;
  font-weight: 600;
}
.signout-link {
  display: inline-block;
  padding: 0.35rem 0.75rem;
  border: 1px solid var(--line);
  border-radius: 0.45rem;
  text-decoration: none;
  color: inherit;
  font-weight: 500;
}
main {
  max-width: 56rem;
  margin: 0 auto;
  padding: 1.25rem 1rem 2rem;
  display: grid;
  gap: 1rem;
}
.card {
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 0.75rem;
  padding: 1.1rem 1.25rem;
}
h1 { font-size: 1.4rem; margin: 0 0 0.5rem; }
h2 { font-size: 1.1rem; margin: 0 0 0.5rem; }
p { margin: 0.4rem 0; }
label { display: block; margin: 0.6rem 0 0.25rem; font-weight: 600; }
input, textarea, select, button {
  width: 100%;
  font: inherit;
  padding: 0.6rem 0.7rem;
  border-radius: 0.5rem;
  border: 1px solid var(--line);
  background: transparent;
  color: inherit;
}
button.primary {
  width: auto;
  margin-top: 0.75rem;
  background: var(--accent);
  border-color: var(--accent);
  color: var(--accent-text);
  font-weight: 600;
  cursor: pointer;
  padding: 0.6rem 1.1rem;
}
.muted { color: var(--muted); font-size: 0.92rem; }
.notice {
  padding: 0.65rem 0.85rem;
  border: 1px solid var(--line);
  border-radius: 0.5rem;
  margin-bottom: 0.75rem;
}
@media (max-width: 600px) {
  .header-inner { flex-direction: column; align-items: flex-start; }
  button.primary { width: 100%; }
}
""".strip()

SECURITY_HEADERS = (
    (
        "Content-Security-Policy",
        "default-src 'self'; style-src 'self'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'",
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "same-origin"),
    ("Cache-Control", "no-store"),
    ("X-Frame-Options", "DENY"),
)


def _header(headers: Mapping[str, str], target: str) -> str:
    lowered = target.lower()
    for name, value in headers.items():
        if name.lower() == lowered:
            return value
    return ""


def same_origin_check(headers: Mapping[str, str]) -> bool:
    """Verify Origin/Referer against Host on browser state-changing requests."""
    host = _header(headers, "Host").strip().lower()
    origin = _header(headers, "Origin").strip()
    referer = _header(headers, "Referer").strip()

    if origin:
        if origin.lower() == "null" or not host:
            return False
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return False
        if not parsed.netloc or parsed.netloc.lower() != host:
            return False

    if referer:
        if not host:
            return False
        try:
            parsed_ref = urlsplit(referer)
        except ValueError:
            return False
        if not parsed_ref.netloc or parsed_ref.netloc.lower() != host:
            return False

    return True


class CSRFManager:
    """HMAC-SHA256 CSRF tokens bound to the verified request identity."""

    def __init__(self, secret_key: str, *, clock: Callable[[], float] = time.time):
        self._key = hmac.new(
            secret_key.encode("utf-8"),
            b"outfit-web-csrf-v1",
            hashlib.sha256,
        ).digest()
        self._clock = clock

    def issue(self, identity: Identity) -> str:
        nonce = secrets.token_hex(16)
        issued_at = int(self._clock())
        sig = self._sign(identity, nonce, issued_at)
        return f"{nonce}.{issued_at}.{sig}"

    def verify(self, token: str, identity: Identity) -> bool:
        if not token:
            return False
        parts = token.strip().split(".")
        if len(parts) != 3:
            return False
        nonce, ts_text, given_sig = parts
        if not nonce or not ts_text.isdigit() or not given_sig:
            return False
        issued_at = int(ts_text)
        now = self._clock()
        if issued_at > now + CSRF_FUTURE_SKEW_SECONDS:
            return False
        if (now - issued_at) > CSRF_TTL_SECONDS:
            return False
        expected = self._sign(identity, nonce, issued_at)
        return hmac.compare_digest(given_sig, expected)

    def _sign(self, identity: Identity, nonce: str, issued_at: int) -> str:
        scope = "svc" if identity.is_service else "usr"
        msg = f"{scope}:{identity.display_name}:{nonce}:{issued_at}".encode()
        return hmac.new(self._key, msg, hashlib.sha256).hexdigest()


def _extract_fields(req: Request) -> dict[str, str]:
    ctype = _header(req.headers, "Content-Type").lower()
    if "multipart/form-data" in ctype:
        fields, _ = parse_multipart(_header(req.headers, "Content-Type"), req.body)
        return fields
    if not req.body:
        return {}
    return parse_form(req.body)


def _html_page(
    title: str,
    body: str,
    *,
    status: int = 200,
    csrf_token: str = "",
    headers: list[tuple[str, str]] | None = None,
) -> Response:
    meta_csrf = f'<meta name="csrf-token" content="{e(csrf_token)}">' if csrf_token else ""
    doc = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"{meta_csrf}<title>{e(title)}</title>"
        '<link rel="stylesheet" href="/static/app.css"></head>'
        f"<body>{body}</body></html>"
    )
    resp_headers = [
        ("Content-Type", "text/html; charset=utf-8"),
        *SECURITY_HEADERS,
        *(headers or []),
    ]
    return Response(status, doc.encode("utf-8"), resp_headers)


def _generic_forbidden() -> Response:
    body = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Access denied</title></head>"
        "<body><main><h1>403 Forbidden</h1>"
        "<p>Access denied.</p></main></body></html>"
    )
    return Response(
        403,
        body.encode("utf-8"),
        [("Content-Type", "text/html; charset=utf-8"), *SECURITY_HEADERS],
    )


def _json_response(status: int, payload: object) -> Response:
    raw = json.dumps(payload).encode("utf-8")
    return Response(
        status,
        raw,
        [("Content-Type", "application/json; charset=utf-8"), *SECURITY_HEADERS],
    )


def _redirect(to: str, *, clear_cookies: bool = False) -> Response:
    headers = [("Location", to), *SECURITY_HEADERS]
    if clear_cookies:
        headers.append(("Set-Cookie", "outfit_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"))
        headers.append(
            ("Set-Cookie", "CF_Authorization=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
        )
    return Response(303, b"", headers)


class WebApp:
    """HTTP application shell guarded on every route by one Access verifier."""

    def __init__(
        self,
        config: WebConfig,
        *,
        verifier: AccessVerifier | None = None,
        csrf: CSRFManager | None = None,
        log_fn: Callable[[str], None] | None = None,
    ):
        self.config = config
        self._log_fn = log_fn or (lambda msg: print(msg, file=sys.stderr, flush=True))
        self.verifier = verifier or AccessVerifier(config, log_fn=self._log_fn)
        self.csrf = csrf or CSRFManager(config.secret_key)
        self._lock = threading.Lock()
        self._notes: dict[str, str] = {}

    def verify_request(self, headers: Mapping[str, str]) -> Identity | None:
        try:
            return self.verifier.verify(headers)
        except AuthRejected as err:
            self.verifier.log_failure(err.category)
            return None

    def handle(self, req: Request, *, identity: Identity | None = None) -> Response:
        if identity is None:
            identity = self.verify_request(req.headers)
        if identity is None:
            return _generic_forbidden()

        path, _, query = req.path.partition("?")
        method = req.method.upper()

        if method in ("POST", "PUT", "PATCH", "DELETE"):
            if not same_origin_check(req.headers):
                self._log_fn("outfit web: csrf_failure category=cross_origin")
                return _generic_forbidden()
            try:
                fields = _extract_fields(req)
            except Exception:
                self._log_fn("outfit web: csrf_failure category=malformed_body")
                return _generic_forbidden()
            csrf_token = (
                _header(req.headers, "X-CSRF-Token").strip() or fields.get("csrf_token", "").strip()
            )
            if not self.csrf.verify(csrf_token, identity):
                self._log_fn("outfit web: csrf_failure category=invalid_token")
                return _generic_forbidden()
        else:
            fields = {}

        if path == "/static/app.css" and method in ("GET", "HEAD"):
            return Response(
                200,
                WEB_CSS.encode("utf-8"),
                [("Content-Type", "text/css; charset=utf-8"), *SECURITY_HEADERS],
            )

        if path in ("/health", "/healthz", "/api/health") and method in ("GET", "HEAD"):
            return _json_response(200, {"status": "ok"})

        if path == "/logout" and method in ("GET", "HEAD", "POST"):
            return _redirect(self.config.logout_url, clear_cookies=True)

        if path == "/cdn-cgi/access/logout" and method in ("GET", "HEAD"):
            return _html_page(
                "Signed out",
                '<main><section class="card"><h1>Signed out</h1>'
                "<p>Your local session cookies have been cleared.</p>"
                '<p><a href="/">Return to Outfit Agent</a></p></section></main>',
                headers=[
                    ("Set-Cookie", "outfit_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"),
                    ("Set-Cookie", "CF_Authorization=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"),
                ],
            )

        if path == "/session/note" and method == "POST":
            note_text = (fields.get("note") or fields.get("name") or "").strip()[:MAX_NOTE_CHARS]
            with self._lock:
                self._notes[identity.display_name] = note_text
            return _redirect("/?saved=1")

        if path == "/" and method in ("GET", "HEAD"):
            return self._home(identity, query)

        return _html_page(
            "Not found",
            '<main><section class="card"><h1>Not found</h1>'
            '<p>That page does not exist.</p><p><a href="/">Home</a></p></section></main>',
            status=404,
            csrf_token=self.csrf.issue(identity),
        )

    def _home(self, identity: Identity, query: str) -> Response:
        csrf_token = self.csrf.issue(identity)
        with self._lock:
            saved_note = self._notes.get(identity.display_name, "")

        saved_banner = ""
        if query:
            try:
                params = parse_form(query.encode("utf-8"))
            except Exception:
                params = {}
            if params.get("saved") == "1":
                saved_banner = '<p class="notice">Session note updated.</p>'

        dev_badge = '<span class="dev-badge">Development Mode</span>' if identity.is_dev else ""
        identity_label = (
            f"Service: {e(identity.common_name)}"
            if identity.is_service
            else f"Signed in as {e(identity.email)}"
        )
        note_preview = f'<p class="muted">Saved note: {e(saved_note)}</p>' if saved_note else ""

        body = (
            "<header><div class='header-inner'>"
            "<a class='brand' href='/'>Outfit Agent</a>"
            "<div class='identity-bar'>"
            f"<span class='user-pill'>{identity_label}</span>"
            f"{dev_badge}"
            f"<a class='signout-link' href='{e(self.config.logout_url)}'>Sign out</a>"
            "</div></div></header>"
            "<main>"
            "<section class='card'>"
            "<h1>Welcome to Outfit Agent</h1>"
            f"<p>Authenticated account: <strong>{e(identity.display_name)}</strong></p>"
            "<p class='muted'>Protected by Cloudflare Access verification and CSRF protection.</p>"
            "</section>"
            "<section class='card'>"
            "<h2>Session Note</h2>"
            f"{saved_banner}{note_preview}"
            "<form method='post' action='/session/note'>"
            f"<input type='hidden' name='csrf_token' value='{e(csrf_token)}'>"
            "<label for='note'>Quick session note</label>"
            f"<textarea id='note' name='note' rows='2' maxlength='{MAX_NOTE_CHARS}' "
            "placeholder='Optional note for this session'>"
            f"{e(saved_note)}</textarea>"
            "<button class='primary' type='submit'>Save note</button>"
            "</form>"
            "</section>"
            "</main>"
        )
        return _html_page("Outfit Agent", body, status=200, csrf_token=csrf_token)


class WebHandler(BaseHTTPRequestHandler):
    """HTTP handler bridging ThreadingHTTPServer to WebApp without logging secrets."""

    timeout = 30
    protocol_version = "HTTP/1.1"

    def version_string(self) -> str:
        return "outfit-web"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _app(self) -> WebApp:
        return self.server.app  # type: ignore[attr-defined]

    def _reply(self, res: Response, *, head_only: bool = False) -> None:
        try:
            self.send_response(res.status)
            for name, value in res.headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(res.body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only and res.body:
                self.wfile.write(res.body)
        except (TimeoutError, ConnectionError):
            self.close_connection = True

    def _dispatch(self, method: str, *, read_body: bool = False) -> None:
        app = self._app()
        # Verify Access identity on every route before reading any request body.
        identity = app.verify_request(self.headers)
        if identity is None:
            self.close_connection = True
            self._reply(_generic_forbidden(), head_only=(method == "HEAD"))
            return

        body = b""
        if read_body:
            raw_len = (self.headers.get("Content-Length") or "").strip()
            if not raw_len:
                if method == "POST":
                    self._reply(
                        _html_page("Length required", "<p>Content-Length required.</p>", status=411)
                    )
                    return
                length = 0
            elif not (raw_len.isascii() and raw_len.isdigit()):
                self._reply(_html_page("Bad request", "<p>Invalid Content-Length.</p>", status=400))
                return
            else:
                length = int(raw_len)
            if length > MAX_WEB_BODY:
                self.close_connection = True
                self._reply(
                    _html_page("Payload too large", "<p>Request body too large.</p>", status=413)
                )
                return
            if length > 0:
                try:
                    body = self.rfile.read(length)
                except (TimeoutError, ConnectionError):
                    self.close_connection = True
                    return
                if len(body) != length:
                    self.close_connection = True
                    return

        req = Request(method, self.path, self.headers, body, self.client_address[0])
        res = app.handle(req, identity=identity)
        self._reply(res, head_only=(method == "HEAD"))

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_HEAD(self) -> None:
        self._dispatch("HEAD")

    def do_POST(self) -> None:
        self._dispatch("POST", read_body=True)

    def do_PUT(self) -> None:
        self._dispatch("PUT", read_body=True)

    def do_PATCH(self) -> None:
        self._dispatch("PATCH", read_body=True)

    def do_DELETE(self) -> None:
        self._dispatch("DELETE", read_body=True)


class WebServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"

    def handle_error(self, request: object, client_address: object) -> None:
        print(f"outfit web: connection failed: {sys.exc_info()[0]}", file=sys.stderr)


def run_web(config: WebConfig) -> None:
    """Start the `outfit web` HTTP server."""
    if config.is_dev and config.dev_auth_email:
        print(
            f"WARNING: outfit web running in development mode with local identity "
            f"DEV_AUTH_EMAIL={config.dev_auth_email}; "
            "Cloudflare Access JWT verification is bypassed.",
            file=sys.stderr,
            flush=True,
        )
    config.data_dir.mkdir(parents=True, exist_ok=True)
    app = WebApp(config)
    try:
        server = WebServer((config.host, config.port), WebHandler)
    except (OSError, OverflowError) as err:
        raise AccessError(f"couldn't listen on {config.host}:{config.port}: {err}") from err
    server.app = app  # type: ignore[attr-defined]
    actual_port = server.server_port
    print(f"outfit web listening on http://{config.host}:{actual_port}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()

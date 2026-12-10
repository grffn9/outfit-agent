"""Authenticated, CSRF-protected Python web shell for `outfit web`."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from .access import AccessConfig, AccessError, AccessIdentity, AccessVerifier
from .config import Config
from .serve import BadRequest, parse_multipart

MAX_BODY = 64 * 1024
CSRF_TTL_SECONDS = 12 * 3600

APP_CSS = """\
:root {
  color-scheme: light dark;
  --bg: #f8fafc;
  --surface: #ffffff;
  --text: #0f172a;
  --muted: #475569;
  --line: #cbd5e1;
  --accent: #1d4ed8;
  --accent-text: #ffffff;
  --ok-bg: #ecfdf5;
  --ok-line: #10b981;
  --warn-bg: #fffbeb;
  --warn-line: #f59e0b;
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
    --ok-bg: #064e3b;
    --ok-line: #34d399;
    --warn-bg: #451a03;
    --warn-line: #fbbf24;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  font: 16px/1.5 system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
  background: var(--bg);
  color: var(--text);
}
.shell {
  max-width: 56rem;
  margin: 0 auto;
  padding: 1rem;
}
header.topbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
  padding: 0.9rem 1.1rem;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 0.75rem;
}
.brand {
  font-size: 1.2rem;
  font-weight: 700;
  margin: 0;
}
.identity {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.75rem;
}
.pill {
  display: inline-block;
  padding: 0.2rem 0.6rem;
  border-radius: 999px;
  border: 1px solid var(--line);
  font-size: 0.9rem;
}
a.btn-link, button {
  display: inline-block;
  font: inherit;
  padding: 0.5rem 0.9rem;
  border-radius: 0.5rem;
  border: 1px solid var(--line);
  background: transparent;
  color: inherit;
  text-decoration: none;
  cursor: pointer;
}
button.primary {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--accent-text);
  font-weight: 600;
}
main {
  margin-top: 1rem;
  display: grid;
  gap: 1rem;
}
.card {
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 0.75rem;
  padding: 1rem 1.1rem;
}
.notice {
  padding: 0.75rem 0.9rem;
  border-radius: 0.5rem;
  border: 1px solid var(--ok-line);
  background: var(--ok-bg);
}
.notice.warn {
  border-color: var(--warn-line);
  background: var(--warn-bg);
}
.muted {
  color: var(--muted);
  font-size: 0.95rem;
}
.meta-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(12rem, 1fr));
  gap: 0.75rem;
  margin-top: 0.75rem;
}
label {
  display: block;
  margin-bottom: 0.35rem;
  font-weight: 600;
}
input[type="text"] {
  width: 100%;
  max-width: 24rem;
  font: inherit;
  padding: 0.55rem 0.7rem;
  border-radius: 0.5rem;
  border: 1px solid var(--line);
  background: var(--bg);
  color: var(--text);
  margin-bottom: 0.65rem;
}
@media (max-width: 600px) {
  .shell { padding: 0.75rem; }
  header.topbar { flex-direction: column; align-items: flex-start; }
}
"""

SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    (
        "Content-Security-Policy",
        "default-src 'none'; style-src 'self'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'",
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "same-origin"),
    ("Cache-Control", "no-store"),
)

_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class WebError(RuntimeError):
    """Raised when the web server cannot bind or start."""


@dataclass
class WebRequest:
    method: str
    path: str
    headers: Mapping[str, str]
    body: bytes = b""
    client: str = ""


@dataclass
class WebResponse:
    status: int
    body: bytes = b""
    headers: list[tuple[str, str]] = field(default_factory=list)


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def _header_ci(headers: Mapping[str, str], target: str) -> str:
    lowered = target.lower()
    for name, value in headers.items():
        if name.lower() == lowered:
            return value
    return ""


def _log_event(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def issue_csrf_token(secret: bytes, subject: str, now: float) -> str:
    """Create a stateless HMAC-signed CSRF token bound to the verified identity."""
    nonce = secrets.token_urlsafe(16)
    ts = str(int(now))
    msg = f"{subject}\n{nonce}\n{ts}".encode()
    sig = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    return f"{nonce}.{ts}.{sig}"


def verify_csrf_token(secret: bytes, subject: str, token: str, now: float) -> bool:
    """Verify a CSRF token's signature, bound subject, and age."""
    parts = token.strip().split(".")
    if len(parts) != 3:
        return False
    nonce, ts_str, sig = parts
    if not nonce or not ts_str or not sig:
        return False
    try:
        ts = int(ts_str)
    except ValueError:
        return False
    current = int(now)
    if current - ts > CSRF_TTL_SECONDS or ts - current > 60:
        return False
    msg = f"{subject}\n{nonce}\n{ts_str}".encode()
    expected = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def check_same_origin(headers: Mapping[str, str]) -> str | None:
    """Validate Origin/Referer/Sec-Fetch-Site against Host; return failure category or None."""
    sec_fetch_site = _header_ci(headers, "Sec-Fetch-Site").strip().lower()
    if sec_fetch_site == "cross-site":
        return "cross_site_fetch"

    host = _header_ci(headers, "Host").strip().lower()
    origin = _header_ci(headers, "Origin").strip()
    if origin:
        if origin.lower() == "null" or not host:
            return "cross_origin"
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return "cross_origin"
        if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != host:
            return "cross_origin"
        return None

    referer = _header_ci(headers, "Referer").strip()
    if referer:
        if not host:
            return "cross_origin_referer"
        try:
            parsed = urlsplit(referer)
        except ValueError:
            return "cross_origin_referer"
        if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != host:
            return "cross_origin_referer"
    return None


def _extract_csrf_token(req: WebRequest) -> str:
    header_tok = _header_ci(req.headers, "X-CSRF-Token").strip()
    content_type = _header_ci(req.headers, "Content-Type").strip()
    form_tok = ""
    if req.body:
        if content_type.lower().startswith("multipart/form-data"):
            try:
                fields, _ = parse_multipart(content_type, req.body)
                form_tok = fields.get("csrf_token", "").strip()
            except BadRequest:
                return ""
        elif not content_type or content_type.lower().startswith(
            "application/x-www-form-urlencoded"
        ):
            try:
                pairs = parse_qsl(
                    req.body.decode("utf-8"),
                    keep_blank_values=True,
                    max_num_fields=100,
                )
                form_tok = dict(pairs).get("csrf_token", "").strip()
            except (UnicodeDecodeError, ValueError):
                return ""
    if header_tok and form_tok and not hmac.compare_digest(header_tok, form_tok):
        return ""
    return header_tok or form_tok


def _html_response(status: int, title: str, body_html: str, *, csrf_token: str = "") -> WebResponse:
    csrf_meta = f'<meta name="csrf-token" content="{_e(csrf_token)}">' if csrf_token else ""
    doc = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"{csrf_meta}<title>{_e(title)}</title>"
        '<link rel="stylesheet" href="/static/app.css"></head>'
        f"<body>{body_html}</body></html>"
    )
    headers = [("Content-Type", "text/html; charset=utf-8"), *SECURITY_HEADERS]
    return WebResponse(status, doc.encode("utf-8"), headers)


def _json_response(status: int, payload: Any) -> WebResponse:
    body = json.dumps(payload).encode("utf-8")
    headers = [("Content-Type", "application/json; charset=utf-8"), *SECURITY_HEADERS]
    return WebResponse(status, body, headers)


def _redirect(location: str, extra_headers: list[tuple[str, str]] | None = None) -> WebResponse:
    headers = [("Location", location), *SECURITY_HEADERS]
    if extra_headers:
        headers.extend(extra_headers)
    return WebResponse(303, b"", headers)


def _generic_403() -> WebResponse:
    # Keep 403 body generic with no user data, credentials, or failure specifics.
    doc = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Access denied</title></head>"
        "<body><main><h1>403 Forbidden</h1><p>Access denied.</p></main></body></html>"
    )
    headers = [("Content-Type", "text/html; charset=utf-8"), *SECURITY_HEADERS]
    return WebResponse(403, doc.encode("utf-8"), headers)


class WebApp:
    """Access-guarded, CSRF-protected HTTP application shell."""

    def __init__(
        self,
        access_config: AccessConfig,
        *,
        app_config: Config | None = None,
        verifier: AccessVerifier | None = None,
        wall_clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
        fetch_json: Callable[[str], Any] | None = None,
    ):
        self.access_config = access_config
        self.app_config = app_config
        self.verifier = verifier or AccessVerifier(
            access_config, fetch_json=fetch_json, clock=mono_clock
        )
        self.wall_clock = wall_clock
        self._csrf_secret = hashlib.sha256(
            b"outfit-web-csrf:" + access_config.secret_key.encode("utf-8")
        ).digest()

    def handle(self, req: WebRequest) -> WebResponse:
        path, _, query = req.path.partition("?")
        method = req.method.upper()

        # Shared Access verification layer protects every route and HTTP method.
        try:
            identity = self.verifier.verify(req.headers)
        except AccessError as err:
            _log_event(f"outfit web: auth failed ({err.category}) on {method} {path}")
            return _generic_403()

        if method in _STATE_CHANGING_METHODS:
            origin_err = check_same_origin(req.headers)
            if origin_err is not None:
                _log_event(f"outfit web: csrf failed ({origin_err}) on {method} {path}")
                return _generic_403()
            csrf_tok = _extract_csrf_token(req)
            if not verify_csrf_token(
                self._csrf_secret, identity.subject, csrf_tok, self.wall_clock()
            ):
                _log_event(f"outfit web: csrf failed (invalid_csrf_token) on {method} {path}")
                return _generic_403()

        return self._dispatch(method, path, query, identity)

    def _dispatch(
        self,
        method: str,
        path: str,
        query: str,
        identity: AccessIdentity,
    ) -> WebResponse:
        if path in ("/health", "/healthz", "/api/health") and method in ("GET", "HEAD"):
            return _json_response(200, {"status": "ok"})

        if path == "/static/app.css" and method in ("GET", "HEAD"):
            headers = [("Content-Type", "text/css; charset=utf-8"), *SECURITY_HEADERS]
            return WebResponse(200, APP_CSS.encode("utf-8"), headers)

        if path == "/logout" and method in ("GET", "HEAD"):
            return _redirect(self.access_config.logout_url)

        if path == "/" and method in ("GET", "HEAD"):
            return self._render_home(identity, query)

        if path == "/session/check" and method == "POST":
            return _redirect("/?checked=1")

        return _html_response(
            404,
            "Not found",
            '<div class="shell"><div class="card"><h1>Not found</h1>'
            '<p class="muted">There is no page at this address.</p>'
            '<p><a class="btn-link" href="/">Back home</a></p></div></div>',
        )

    def _render_home(self, identity: AccessIdentity, query: str) -> WebResponse:
        csrf_token = issue_csrf_token(self._csrf_secret, identity.subject, self.wall_clock())
        params = dict(parse_qsl(query, keep_blank_values=True))
        notices: list[str] = []
        if identity.auth_method == "dev":
            notices.append(
                '<p class="notice warn">Development mode active: using local identity '
                f"<strong>{_e(identity.display_name)}</strong>.</p>"
            )
        if params.get("checked") == "1":
            notices.append('<p class="notice">Session and CSRF check verified.</p>')

        units = self.app_config.units if self.app_config else "us"
        country = self.app_config.country if self.app_config else "US"
        identity_label = (
            f"Service token: {identity.common_name}"
            if identity.is_service_token
            else identity.email
        )

        body = (
            '<div class="shell">'
            '<header class="topbar">'
            '<h1 class="brand">Outfit Agent</h1>'
            '<div class="identity">'
            f'<span class="pill" data-testid="verified-identity">{_e(identity_label)}</span>'
            f'<a class="btn-link" href="{_e(self.access_config.logout_url)}">Sign out</a>'
            "</div>"
            "</header>"
            "<main>" + "".join(notices) + '<section class="card">'
            "<h2>Authenticated Workspace</h2>"
            "<p>Signed in via Cloudflare Access as "
            f"<strong>{_e(identity_label)}</strong>.</p>"
            '<div class="meta-grid">'
            '<div><span class="muted">Environment</span>'
            f"<div>{_e(self.access_config.app_env)}</div></div>"
            f'<div><span class="muted">Units</span><div>{_e(units)}</div></div>'
            f'<div><span class="muted">Country</span><div>{_e(country)}</div></div>'
            "</div>"
            "</section>"
            '<section class="card">'
            "<h2>Session Check</h2>"
            '<p class="muted">Verify same-origin and CSRF protection on browser writes.</p>'
            '<form method="post" action="/session/check">'
            f'<input type="hidden" name="csrf_token" value="{_e(csrf_token)}">'
            '<label for="session-note">Note (optional)</label>'
            '<input id="session-note" name="note" type="text" placeholder="Optional check note">'
            '<div><button type="submit" class="primary">Verify session</button></div>'
            "</form>"
            "</section>"
            "</main>"
            "</div>"
        )
        return _html_response(200, "Outfit Agent", body, csrf_token=csrf_token)


class _WebHandler(BaseHTTPRequestHandler):
    """HTTP handler forwarding every method/route through WebApp.handle."""

    timeout = 60

    def version_string(self) -> str:
        return "outfit-web"

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _app(self) -> WebApp:
        return self.server.app  # type: ignore[attr-defined]

    def _dispatch_request(self, body: bytes = b"", *, head_only: bool = False) -> None:
        req = WebRequest(
            method=self.command,
            path=self.path,
            headers=self.headers,
            body=body,
            client=self.client_address[0],
        )
        res = self._app().handle(req)
        self._reply(res, head_only=head_only)

    def _reply(self, res: WebResponse, *, head_only: bool = False) -> None:
        try:
            self.send_response(res.status)
            for name, value in res.headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(res.body)))
            self.end_headers()
            if not head_only:
                self.wfile.write(res.body)
        except (TimeoutError, ConnectionError):
            self.close_connection = True

    def _verify_or_403(self) -> bool:
        try:
            self._app().verifier.verify(self.headers)
            return True
        except AccessError as err:
            path, _, _ = self.path.partition("?")
            _log_event(f"outfit web: auth failed ({err.category}) on {self.command} {path}")
            self._reply(_generic_403())
            return False

    def _read_body_and_dispatch(self) -> None:
        raw_len = (self.headers.get("Content-Length") or "").strip()
        if not raw_len:
            self._dispatch_request(b"")
            return
        if not (raw_len.isascii() and raw_len.isdigit()):
            if self._verify_or_403():
                self._reply(
                    WebResponse(
                        400,
                        b"Invalid Content-Length",
                        [("Content-Type", "text/plain; charset=utf-8"), *SECURITY_HEADERS],
                    )
                )
            return
        length = int(raw_len)
        if length > MAX_BODY:
            if self._verify_or_403():
                self._reply(
                    WebResponse(
                        413,
                        b"Request body too large",
                        [("Content-Type", "text/plain; charset=utf-8"), *SECURITY_HEADERS],
                    )
                )
            return
        try:
            body = self.rfile.read(length)
        except (TimeoutError, ConnectionError):
            self.close_connection = True
            return
        if len(body) == length:
            self._dispatch_request(body)

    def do_GET(self) -> None:
        self._dispatch_request()

    def do_HEAD(self) -> None:
        self._dispatch_request(head_only=True)

    def do_POST(self) -> None:
        self._read_body_and_dispatch()

    def do_PUT(self) -> None:
        self._read_body_and_dispatch()

    def do_PATCH(self) -> None:
        self._read_body_and_dispatch()

    def do_DELETE(self) -> None:
        self._read_body_and_dispatch()


class _WebServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        _log_event(f"outfit web: connection failed ({sys.exc_info()[0]})")


def run_web(access_config: AccessConfig, *, app_config: Config | None = None) -> None:
    """Start the Access-protected web server and block until interrupted."""
    for warning in access_config.startup_warnings:
        _log_event(warning)
    access_config.web_data.mkdir(parents=True, exist_ok=True)
    app = WebApp(access_config, app_config=app_config)
    try:
        server = _WebServer((access_config.host, access_config.port), _WebHandler)
    except (OSError, OverflowError) as err:
        raise WebError(
            f"couldn't listen on {access_config.host}:{access_config.port}: {err}"
        ) from err
    server.app = app  # type: ignore[attr-defined]
    actual_port = server.server_port
    print(
        f"Outfit web listening on http://{access_config.host}:{actual_port} "
        f"(env={access_config.app_env})",
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()

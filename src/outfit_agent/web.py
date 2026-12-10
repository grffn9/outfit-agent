"""`outfit web`: authenticated, CSRF-protected Python web shell behind Cloudflare Access."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .access import (
    AccessConfig,
    AccessDenied,
    AccessVerifier,
    StartupConfigError,
    VerifiedIdentity,
)
from .config import Config
from .serve import Request, Response, e, parse_form, parse_multipart

MAX_FORM_BYTES = 64 * 1024
CSRF_TTL_SECONDS = 12 * 3600
STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

CSS = """
:root {
  color-scheme: light dark;
  --bg: #f8fafc;
  --card: #ffffff;
  --text: #0f172a;
  --muted: #475569;
  --line: #cbd5e1;
  --accent: #2563eb;
  --accent-text: #ffffff;
  --warn-bg: #fef3c7;
  --warn-border: #d97706;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0f172a;
    --card: #1e293b;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --line: #334155;
    --accent: #3b82f6;
    --warn-bg: #451a03;
    --warn-border: #f59e0b;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  font: 16px/1.5 system-ui, -apple-system, sans-serif;
  background: var(--bg);
  color: var(--text);
}
header {
  border-bottom: 1px solid var(--line);
  background: var(--card);
}
.header-inner {
  max-width: 52rem;
  margin: 0 auto;
  padding: .85rem 1rem;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: .75rem;
}
.brand { font-weight: 700; font-size: 1.1rem; text-decoration: none; color: inherit; }
.account { display: flex; flex-wrap: wrap; align-items: center; gap: .75rem; font-size: .95rem; }
.identity { color: var(--muted); }
a.logout {
  display: inline-block;
  padding: .35rem .75rem;
  border: 1px solid var(--line);
  border-radius: .45rem;
  color: inherit;
  text-decoration: none;
}
main { max-width: 52rem; margin: 0 auto; padding: 1.25rem 1rem 2rem; }
.card {
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: .75rem;
  padding: 1rem 1.1rem;
  margin-bottom: 1rem;
}
h1 { font-size: 1.45rem; margin: 0 0 .5rem; }
h2 { font-size: 1.1rem; margin: 0 0 .5rem; }
label { display: block; margin: .5rem 0 .25rem; font-weight: 600; }
input, button {
  width: 100%;
  font: inherit;
  padding: .6rem .75rem;
  border-radius: .5rem;
  border: 1px solid var(--line);
  background: transparent;
  color: inherit;
}
button.primary {
  margin-top: .75rem;
  width: auto;
  cursor: pointer;
  background: var(--accent);
  border-color: var(--accent);
  color: var(--accent-text);
  font-weight: 600;
}
.note {
  padding: .75rem .9rem;
  border: 1px solid var(--line);
  border-radius: .5rem;
  margin: 0 0 1rem;
}
.warn { background: var(--warn-bg); border-color: var(--warn-border); }
.muted { color: var(--muted); font-size: .92rem; }
""".strip()

SECURITY_HEADERS = (
    (
        "Content-Security-Policy",
        "default-src 'none'; style-src 'self'; img-src 'self'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "same-origin"),
    ("Cache-Control", "no-store"),
)


class WebError(RuntimeError):
    """Raised when the web server cannot bind or start."""


class CSRFFailure(Exception):
    """Raised when same-origin or CSRF token verification fails."""

    def __init__(self, category: str):
        super().__init__(category)
        self.category = category


def _header_ci(headers: Mapping[str, str], target: str) -> str:
    lowered = target.lower()
    for name, value in headers.items():
        if name.lower() == lowered:
            return value
    return ""


def verify_same_origin(headers: Mapping[str, str], scheme: str) -> bool:
    """Compare the browser's origin to the public scheme and request authority."""
    host = _header_ci(headers, "Host").strip()
    if not host or any(char in host for char in "/?#@\\"):
        return False
    default_port = 443 if scheme == "https" else 80
    origin = _header_ci(headers, "Origin").strip()
    referer = _header_ci(headers, "Referer").strip()
    try:
        target = urlsplit(f"{scheme}://{host}")
        for value in (origin, referer):
            if not value:
                continue
            source = urlsplit(value)
            if (
                source.scheme != scheme
                or source.username is not None
                or not source.hostname
                or source.hostname != target.hostname
                or (source.port if source.port is not None else default_port)
                != (target.port if target.port is not None else default_port)
            ):
                return False
    except ValueError:
        return False
    return bool(origin or referer)


class CSRFProtector:
    """Stateless HMAC-SHA256 CSRF token issuer and verifier bound to verified identity."""

    def __init__(
        self,
        secret: bytes,
        *,
        clock: Callable[[], float] = time.time,
        ttl_seconds: int = CSRF_TTL_SECONDS,
    ):
        self.secret = secret
        self.clock = clock
        self.ttl_seconds = ttl_seconds

    def _sign(self, identity_key: str, ts_hex: str, nonce: str) -> str:
        msg = f"{identity_key}:{ts_hex}:{nonce}".encode()
        return hmac.new(self.secret, msg, hashlib.sha256).hexdigest()

    def issue(self, identity: VerifiedIdentity) -> str:
        ts_hex = f"{int(self.clock()):x}"
        nonce = secrets.token_hex(16)
        sig = self._sign(identity.key, ts_hex, nonce)
        return f"{ts_hex}.{nonce}.{sig}"

    def verify(self, token: str, identity: VerifiedIdentity) -> bool:
        match = re.fullmatch(r"([0-9a-f]{1,16})\.([0-9a-f]{32})\.([0-9a-f]{64})", token.strip())
        if match is None:
            return False
        ts_hex, nonce, sig = match.groups()
        issued = int(ts_hex, 16)
        age = self.clock() - issued
        if age < -5 or age > self.ttl_seconds:
            return False
        expected = self._sign(identity.key, ts_hex, nonce)
        return hmac.compare_digest(sig, expected)


@dataclass(frozen=True)
class WebConfig:
    """Resolved settings for `outfit web`."""

    access: AccessConfig
    data_dir: Path
    host: str
    port: int
    units: str
    zip_code: str
    day_hours: tuple[int, int]

    @classmethod
    def from_env(
        cls,
        cfg: Config,
        env: Mapping[str, str],
        *,
        host: str | None = None,
        port: int | None = None,
    ) -> WebConfig:
        access = AccessConfig.from_env(env)
        raw_host = (host if host is not None else env.get("APP_HOST") or "127.0.0.1").strip()
        if not raw_host:
            raise StartupConfigError("APP_HOST must not be empty")

        if port is not None:
            resolved_port = port
        else:
            raw_port = (env.get("APP_PORT") or env.get("PORT") or "8000").strip()
            try:
                resolved_port = int(raw_port)
            except ValueError as err:
                raise StartupConfigError(f"APP_PORT must be an integer, got '{raw_port}'") from err
        if not 0 <= resolved_port <= 65535:
            raise StartupConfigError(f"APP_PORT must be between 0 and 65535, got {resolved_port}")

        raw_data = (env.get("OUTFIT_WEB_DATA") or "").strip()
        data_dir = Path(raw_data).expanduser() if raw_data else (cfg.data / "web")
        if not data_dir.is_absolute():
            data_dir = cfg.root / data_dir

        return cls(
            access=access,
            data_dir=data_dir,
            host=raw_host,
            port=resolved_port,
            units=cfg.units,
            zip_code=cfg.zip,
            day_hours=cfg.day_hours,
        )


def _extract_csrf_token(req: Request) -> tuple[str, dict[str, str]]:
    header_tok = _header_ci(req.headers, "X-CSRF-Token").strip()
    ctype = _header_ci(req.headers, "Content-Type")
    fields: dict[str, str] = {}
    if req.body:
        if ctype.partition(";")[0].strip().lower() == "multipart/form-data":
            fields, _ = parse_multipart(ctype, req.body)
        else:
            fields = parse_form(req.body)
    form_tok = fields.get("csrf_token", "").strip()
    return (form_tok or header_tok), fields


class WebApp:
    """HTTP application shell enforcing Access verification and CSRF on all routes."""

    def __init__(
        self,
        web_config: WebConfig,
        *,
        verifier: AccessVerifier | None = None,
        csrf: CSRFProtector | None = None,
        log_stderr: Callable[[str], None] | None = None,
    ):
        self.config = web_config
        self.verifier = verifier or AccessVerifier(web_config.access)
        self.csrf = csrf or CSRFProtector(web_config.access.app_secret)
        self._log = log_stderr or (lambda msg: print(msg, file=sys.stderr, flush=True))
        self._lock = threading.Lock()
        self._notes: dict[str, str] = {}

    def authenticate(self, headers: Mapping[str, str]) -> VerifiedIdentity | None:
        try:
            return self.verifier.authenticate(headers)
        except AccessDenied as err:
            self._log(err.category)
            return None

    def handle(self, req: Request) -> Response:
        identity = self.authenticate(req.headers)
        if identity is None:
            return self._forbidden()
        return self.handle_verified(req, identity)

    def handle_verified(self, req: Request, identity: VerifiedIdentity) -> Response:
        if req.method in STATE_CHANGING_METHODS:
            try:
                form_fields = self._enforce_csrf(req, identity)
            except CSRFFailure as err:
                self._log(err.category)
                return self._html_notice(
                    "Blocked",
                    "Cross-site request verification failed. Reload and try again.",
                    403,
                )
        else:
            form_fields = {}

        return self._route(req, identity, form_fields)

    def _enforce_csrf(self, req: Request, identity: VerifiedIdentity) -> dict[str, str]:
        # Access terminates HTTPS at the edge. Explicit local identity uses direct HTTP.
        scheme = "http" if identity.is_dev else "https"
        if not verify_same_origin(req.headers, scheme):
            raise CSRFFailure("origin_mismatch")
        try:
            token, fields = _extract_csrf_token(req)
        except Exception as err:
            raise CSRFFailure("invalid_form") from err
        if not token:
            raise CSRFFailure("missing_csrf_token")
        if not self.csrf.verify(token, identity):
            raise CSRFFailure("invalid_csrf_token")
        return fields

    def _route(
        self,
        req: Request,
        identity: VerifiedIdentity,
        form_fields: dict[str, str],
    ) -> Response:
        path, _, query = req.path.partition("?")
        method = req.method.upper()

        if path in ("/health", "/healthz", "/api/health") and method in ("GET", "HEAD"):
            body = b"" if method == "HEAD" else json.dumps({"status": "ok"}).encode("utf-8")
            return Response(
                200,
                body,
                [("Content-Type", "application/json; charset=utf-8"), *SECURITY_HEADERS],
            )

        if path == "/static/style.css" and method in ("GET", "HEAD"):
            body = b"" if method == "HEAD" else CSS.encode("utf-8")
            return Response(
                200,
                body,
                [("Content-Type", "text/css; charset=utf-8"), *SECURITY_HEADERS],
            )

        if path == "/logout" and method in ("GET", "POST"):
            return Response(
                303,
                b"",
                [
                    ("Location", self._logout_url()),
                    ("Set-Cookie", "outfit_csrf=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"),
                    *SECURITY_HEADERS,
                ],
            )

        if path == "/" and method in ("GET", "HEAD"):
            return self._landing(identity, query, head_only=(method == "HEAD"))

        if path == "/workspace/note" and method == "POST":
            note = " ".join(form_fields.get("note", "").split())[:200]
            with self._lock:
                self._notes[identity.key] = note
            return Response(303, b"", [("Location", "/?saved=1"), *SECURITY_HEADERS])

        return self._html_notice("Not found", "There is no such page.", 404)

    def _landing(
        self,
        identity: VerifiedIdentity,
        query: str,
        *,
        head_only: bool = False,
    ) -> Response:
        csrf_token = self.csrf.issue(identity)
        params = parse_form(query.encode("utf-8")) if query else {}
        with self._lock:
            saved_note = self._notes.get(identity.key, "")

        banners: list[str] = []
        if identity.is_dev:
            banners.append(
                '<p class="note warn">Development mode active: local identity is provided by '
                "DEV_AUTH_EMAIL.</p>"
            )
        if params.get("saved") == "1":
            banners.append('<p class="note">Workspace note updated.</p>')

        start_hr, end_hr = self.config.day_hours
        location_label = self.config.zip_code or "not configured"
        identity_label = identity.display_name or "authenticated"

        body_html = (
            f"{''.join(banners)}"
            '<section class="card">'
            "<h1>Outfit Agent</h1>"
            f'<p class="muted">Signed in as <strong>{e(identity_label)}</strong>.</p>'
            f"<p>Default units: <strong>{e(self.config.units)}</strong> | "
            f"Location: <strong>{e(location_label)}</strong> | "
            f"Active hours: <strong>{start_hr:02d}:00–{end_hr:02d}:00</strong></p>"
            "</section>"
            '<section class="card">'
            "<h2>Session check</h2>"
            '<form method="post" action="/workspace/note">'
            f'<input type="hidden" name="csrf_token" value="{e(csrf_token)}">'
            '<label for="note">Workspace note</label>'
            f'<input id="note" name="note" type="text" maxlength="200" '
            f'value="{e(saved_note)}" placeholder="e.g. Packing for weekend trip">'
            '<button type="submit" class="primary">Save note</button>'
            "</form>"
            "</section>"
        )

        doc = self._render_page(
            title="Outfit Agent",
            identity=identity,
            body_html=body_html,
            csrf_token=csrf_token,
        )
        return Response(
            200,
            b"" if head_only else doc.encode("utf-8"),
            [("Content-Type", "text/html; charset=utf-8"), *SECURITY_HEADERS],
        )

    def _logout_url(self) -> str:
        domain = self.config.access.team_domain
        return f"{domain}/cdn-cgi/access/logout" if domain else "/cdn-cgi/access/logout"

    def _render_page(
        self,
        *,
        title: str,
        identity: VerifiedIdentity | None,
        body_html: str,
        csrf_token: str = "",
    ) -> str:
        meta_csrf = f'<meta name="csrf-token" content="{e(csrf_token)}">' if csrf_token else ""
        if identity is not None:
            header_html = (
                '<header><div class="header-inner">'
                '<a class="brand" href="/">Outfit Agent</a>'
                '<div class="account">'
                f'<span class="identity">{e(identity.display_name)}</span>'
                f'<a class="logout" href="{e(self._logout_url())}">Sign out</a>'
                "</div></div></header>"
            )
        else:
            header_html = ""
        return (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"{meta_csrf}<title>{e(title)}</title>"
            '<link rel="stylesheet" href="/static/style.css">'
            f"</head><body>{header_html}<main>{body_html}</main></body></html>"
        )

    def _forbidden(self) -> Response:
        doc = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>Access denied</title></head>"
            "<body><main><h1>Access denied</h1><p>Forbidden.</p></main></body></html>"
        )
        return Response(
            403,
            doc.encode("utf-8"),
            [("Content-Type", "text/html; charset=utf-8"), *SECURITY_HEADERS],
        )

    def _html_notice(self, title: str, message: str, status: int) -> Response:
        doc = self._render_page(
            title=title,
            identity=None,
            body_html=(
                f'<h1>{e(title)}</h1><p class="note">{e(message)}</p><p><a href="/">Home</a></p>'
            ),
        )
        return Response(
            status,
            doc.encode("utf-8"),
            [("Content-Type", "text/html; charset=utf-8"), *SECURITY_HEADERS],
        )


class WebHandler(BaseHTTPRequestHandler):
    """HTTP adapter for WebApp; logs nothing with credentials or query strings."""

    timeout = 60

    def version_string(self) -> str:
        return "outfit-web"

    def log_message(self, format: str, *args) -> None:
        pass

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        app: WebApp = self.server.app  # type: ignore[attr-defined]
        identity = app.authenticate(self.headers)
        if identity is None:
            self.close_connection = True
            self._reply(app._forbidden())
            return False
        self.identity = identity
        return True

    def _reply(self, res: Response) -> None:
        try:
            self.send_response(res.status)
            for name, value in res.headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(res.body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(res.body)
        except (TimeoutError, ConnectionError):
            self.close_connection = True

    def _handle_no_body(self) -> None:
        app: WebApp = self.server.app  # type: ignore[attr-defined]
        req = Request(
            method=self.command,
            path=self.path,
            headers=self.headers,
            body=b"",
            client=self.client_address[0],
        )
        self._reply(app.handle_verified(req, self.identity))

    def _handle_with_body(self) -> None:
        app: WebApp = self.server.app  # type: ignore[attr-defined]
        raw_len = self.headers.get("Content-Length", "0").strip()
        try:
            if not raw_len.isascii() or not raw_len.isdigit():
                raise ValueError
            length = int(raw_len)
        except ValueError:
            self._reply(app._html_notice("Invalid request", "Bad Content-Length.", 400))
            return

        if length > MAX_FORM_BYTES:
            self._reply(app._html_notice("Payload too large", "Form submission is too large.", 413))
            return

        try:
            body = self.rfile.read(length) if length > 0 else b""
        except (TimeoutError, ConnectionError):
            self.close_connection = True
            return

        req = Request(
            method=self.command,
            path=self.path,
            headers=self.headers,
            body=body,
            client=self.client_address[0],
        )
        self._reply(app.handle_verified(req, self.identity))

    def do_GET(self) -> None:
        self._handle_no_body()

    def do_HEAD(self) -> None:
        self._handle_no_body()

    def do_POST(self) -> None:
        self._handle_with_body()

    def do_PUT(self) -> None:
        self._handle_with_body()

    def do_PATCH(self) -> None:
        self._handle_with_body()

    def do_DELETE(self) -> None:
        self._handle_no_body()


class WebServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"


def run_web(
    web_config: WebConfig,
    *,
    app: WebApp | None = None,
) -> None:
    """Validate startup config, emit dev-mode warning if active, and serve forever."""
    web_config.data_dir.mkdir(parents=True, exist_ok=True)
    if web_config.access.is_dev_identity:
        print(
            "warning: APP_ENV=development with DEV_AUTH_EMAIL enabled; "
            "Cloudflare Access JWT verification is bypassed for local development.",
            file=sys.stderr,
            flush=True,
        )

    web_app = app or WebApp(web_config)
    try:
        server = WebServer((web_config.host, web_config.port), WebHandler)
    except (OSError, OverflowError) as err:
        raise WebError(f"couldn't listen on {web_config.host}:{web_config.port}: {err}") from err
    server.app = web_app  # type: ignore[attr-defined]
    actual_port = server.server_port
    print(
        f"outfit web listening on http://{web_config.host}:{actual_port} "
        f"(env={web_config.access.app_env})",
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()

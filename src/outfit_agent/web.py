"""`outfit web`: the browser app, behind Cloudflare Access.

Startup fails closed: unless `APP_ENV=development`, the Access team domain, audience and email
allowlist plus `APP_SECRET_KEY` must all be set. Only in explicit development mode can
`DEV_AUTH_EMAIL` stand in for Access, and that is logged as a warning at startup.

Every request passes `access.AccessGuard` (who is this?) and then `csrf.CSRFGuard` (is this
write from our own page?) before any route runs. Pages are plain HTML with standard links and
forms, so they work without JavaScript.
"""

from __future__ import annotations

import html
import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .access import (
    FORBIDDEN_HTML,
    LOGOUT_PATH,
    AccessGuard,
    AccessSettings,
    AccessVerifier,
    ASGIApp,
    Identity,
    split_list,
)
from .csrf import FIELD as CSRF_FIELD
from .csrf import CSRFGuard, CSRFTokens

log = logging.getLogger("outfit_agent.web")

PRODUCTION = "production"
DEVELOPMENT = "development"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
MIN_SECRET = 32
ACCESS_COOKIE = "CF_Authorization"
REQUIRED_ACCESS = ("CF_ACCESS_TEAM_DOMAIN", "CF_ACCESS_AUD", "ALLOWED_EMAILS")


class WebConfigError(ValueError):
    pass


@dataclass(frozen=True)
class WebSettings:
    app_env: str
    secret_key: str = field(repr=False)
    access: AccessSettings | None = None
    dev_email: str = ""
    warnings: tuple[str, ...] = ()

    @property
    def logout_url(self) -> str:
        return self.access.logout_url if self.access and not self.dev_email else LOGOUT_PATH


def load_settings(env: Mapping[str, str]) -> WebSettings:
    """Check the environment before serving anything; raise WebConfigError if it's unsafe."""

    def get(name: str) -> str:
        return (env.get(name) or "").strip()

    app_env = get("APP_ENV").lower() or PRODUCTION
    if app_env not in (PRODUCTION, DEVELOPMENT):
        raise WebConfigError(f"APP_ENV must be {PRODUCTION} or {DEVELOPMENT}, got '{app_env}'")
    dev_email = get("DEV_AUTH_EMAIL")
    if dev_email and app_env != DEVELOPMENT:
        raise WebConfigError(
            "DEV_AUTH_EMAIL skips Cloudflare Access and only works with APP_ENV=development; "
            "remove it (APP_ENV is unset or production)"
        )
    warnings: list[str] = []

    access = None
    if dev_email:
        if "@" not in dev_email or any(c.isspace() for c in dev_email):
            raise WebConfigError("DEV_AUTH_EMAIL should be an email address")
        dev_email = dev_email.casefold()
        warnings.append(
            f"Development mode: Cloudflare Access is OFF and every request is signed in as "
            f"{dev_email} (DEV_AUTH_EMAIL). Never run this where other people can reach it."
        )
    else:
        missing = [name for name in REQUIRED_ACCESS if not split_list(env.get(name))]
        if missing:
            raise WebConfigError(
                f"Cloudflare Access is not configured: set {', '.join(missing)} "
                "(see .env.example). The web app will not start without it."
            )
        try:
            access = AccessSettings.build(
                get("CF_ACCESS_TEAM_DOMAIN"),
                get("CF_ACCESS_AUD"),
                split_list(env.get("ALLOWED_EMAILS")),
                split_list(env.get("ALLOWED_SERVICE_TOKENS")),
            )
        except ValueError as e:
            raise WebConfigError(f"CF_ACCESS_TEAM_DOMAIN: {e}") from None

    secret = get("APP_SECRET_KEY")
    if not secret:
        if app_env != DEVELOPMENT:
            raise WebConfigError(
                "APP_SECRET_KEY is not set. Make one with: "
                'uv run python -c "import secrets; print(secrets.token_urlsafe(32))"'
            )
        secret = secrets.token_urlsafe(32)
        warnings.append("APP_SECRET_KEY is not set: using a random key until this run ends.")
    elif len(secret) < MIN_SECRET:
        raise WebConfigError(f"APP_SECRET_KEY must be at least {MIN_SECRET} characters long")

    return WebSettings(
        app_env=app_env,
        secret_key=secret,
        access=access,
        dev_email=dev_email,
        warnings=tuple(warnings),
    )


# ---- pages -------------------------------------------------------------------------------

CSS = """
:root { color-scheme: light dark; --fg: #1d1d1f; --bg: #f6f5f2; --card: #fff;
  --muted: #5b5b60; --accent: #2b5d8a; --line: #dcdad4; }
@media (prefers-color-scheme: dark) {
  :root { --fg: #eeeeec; --bg: #161618; --card: #222225; --muted: #b0b0b6;
    --accent: #8cb8e0; --line: #3a3a3f; }
}
* { box-sizing: border-box; }
body { margin: 0; font: 1rem/1.5 system-ui, -apple-system, "Segoe UI", sans-serif;
  color: var(--fg); background: var(--bg); }
a { color: var(--accent); }
a:focus-visible, button:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
.skip { position: absolute; left: -999px; }
.skip:focus { left: 1rem; top: 1rem; background: var(--card); padding: .5rem; }
.bar { display: flex; flex-wrap: wrap; gap: .5rem 1rem; align-items: center;
  justify-content: space-between; padding: .75rem 1rem; border-bottom: 1px solid var(--line);
  background: var(--card); }
.brand { font-weight: 700; text-decoration: none; color: var(--fg); }
.bar nav { display: flex; flex-wrap: wrap; gap: .25rem 1rem; align-items: center; }
.who { color: var(--muted); overflow-wrap: anywhere; }
main { max-width: 42rem; margin: 0 auto; padding: 1.5rem 1rem 3rem; }
h1 { font-size: 1.6rem; line-height: 1.25; margin: 0 0 1rem; }
h2 { font-size: 1.15rem; margin: 0 0 .5rem; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: .75rem;
  padding: 1rem 1.25rem; margin: 0 0 1rem; }
.note { border-left: 4px solid #c27c0e; }
.email { overflow-wrap: anywhere; }
button { font: inherit; padding: .6rem 1rem; min-height: 44px; border-radius: .5rem;
  border: 1px solid var(--accent); background: var(--accent); color: var(--bg); cursor: pointer; }
code { font-size: .95em; }
@media (max-width: 30rem) { h1 { font-size: 1.35rem; } button { width: 100%; } }
"""

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def _e(text: str) -> str:
    return html.escape(text, quote=True)


def identity_of(request: Request) -> Identity:
    identity = getattr(request.state, "identity", None)
    if not isinstance(identity, Identity):  # can't happen behind AccessGuard; fail closed
        raise RuntimeError("request reached a route without a verified identity")
    return identity


class Pages:
    def __init__(self, settings: WebSettings, tokens: CSRFTokens):
        self.settings = settings
        self.tokens = tokens
        form_targets = "'self'"
        if settings.access is not None:
            form_targets += f" {settings.access.issuer}"
        self.csp = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            f"frame-ancestors 'none'; base-uri 'none'; form-action {form_targets}"
        )

    def headers(self) -> dict[str, str]:
        return {**SECURITY_HEADERS, "Content-Security-Policy": self.csp}

    def render(
        self, request: Request, title: str, body: str, token: str | None = None
    ) -> HTMLResponse:
        identity = identity_of(request)
        token = token or self.tokens.issue(identity)
        banner = ""
        if self.settings.dev_email:
            banner = (
                '<p class="card note" role="status">Development mode: Cloudflare Access is off '
                "and you are signed in from <code>DEV_AUTH_EMAIL</code>.</p>"
            )
        doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="csrf-token" content="{_e(token)}">
<title>{_e(title)} · Outfit Agent</title>
<link rel="stylesheet" href="/static/app.css">
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header class="bar">
<a class="brand" href="/">Outfit Agent</a>
<nav aria-label="Account">
<span class="who">Signed in as <strong class="email">{_e(identity.label)}</strong></span>
<a href="{_e(self.settings.logout_url)}">Sign out</a>
</nav>
</header>
<main id="main">
{banner}{body}
</main>
</body>
</html>
"""
        return HTMLResponse(doc, headers=self.headers())

    async def home(self, request: Request) -> Response:
        identity = identity_of(request)
        if not identity.is_user:
            return forbidden()
        token = self.tokens.issue(identity)
        body = f"""<h1>Welcome to Outfit Agent</h1>
<section class="card" aria-labelledby="account">
<h2 id="account">Your account</h2>
<p>You're signed in through Cloudflare Access as
<strong class="email">{_e(identity.email)}</strong>.</p>
</section>
<section class="card" aria-labelledby="next">
<h2 id="next">What's here</h2>
<p>This is the start of the Outfit Agent web app. Your closet, daily picks, trip packing and
shopping will appear on these pages; until then every feature works from the
<code>outfit</code> command line.</p>
</section>
<section class="card" aria-labelledby="leave">
<h2 id="leave">Sign out</h2>
<p>Ends your Cloudflare Access session and clears this site's Access cookie on this
browser.</p>
<form method="post" action="/signout">
<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">
<button type="submit">Sign out of this browser</button>
</form>
</section>
"""
        return self.render(request, "Home", body, token)

    async def health(self, request: Request) -> Response:
        identity_of(request)
        return JSONResponse({"status": "ok"}, headers=SECURITY_HEADERS)

    async def stylesheet(self, request: Request) -> Response:
        return Response(
            CSS,
            media_type="text/css",
            headers={**SECURITY_HEADERS, "Cache-Control": "private, max-age=300"},
        )

    async def signout(self, request: Request) -> Response:
        response = RedirectResponse(self.settings.logout_url, status_code=303)
        response.delete_cookie(ACCESS_COOKIE, path="/")
        return response

    async def access_logout(self, request: Request) -> Response:
        """Cloudflare answers `/cdn-cgi/access/logout` on the app's domain itself; this only
        runs when it doesn't (development, or a request that skipped the edge)."""
        if self.settings.access is not None and not self.settings.dev_email:
            return RedirectResponse(self.settings.access.logout_url, status_code=303)
        body = """<h1>Signed out?</h1>
<p class="card">Development mode has no Cloudflare Access session to end. Stop the server or
unset <code>DEV_AUTH_EMAIL</code> to sign out.</p>
<p><a href="/">Back to the home page</a></p>
"""
        return self.render(request, "Sign out", body)


def forbidden() -> Response:
    return Response(
        FORBIDDEN_HTML, status_code=403, media_type="text/html", headers=SECURITY_HEADERS
    )


def create_app(settings: WebSettings, verifier: AccessVerifier | None = None) -> ASGIApp:
    """The ASGI app: AccessGuard -> CSRFGuard -> routes. Tests pass a verifier with fake keys."""
    tokens = CSRFTokens(settings.secret_key)
    pages = Pages(settings, tokens)
    routes = Starlette(
        routes=[
            Route("/", pages.home, methods=["GET"]),
            Route("/health", pages.health, methods=["GET"]),
            Route("/static/app.css", pages.stylesheet, methods=["GET"]),
            Route("/signout", pages.signout, methods=["POST"]),
            Route(LOGOUT_PATH, pages.access_logout, methods=["GET"]),
        ]
    )
    guarded = CSRFGuard(routes, tokens)
    if settings.dev_email:
        return AccessGuard(guarded, dev_identity=Identity(kind="dev", email=settings.dev_email))
    if verifier is None:
        assert settings.access is not None
        verifier = AccessVerifier(settings.access)
    return AccessGuard(guarded, verifier=verifier)


def run(settings: WebSettings, host: str, port: int) -> None:
    import uvicorn

    for warning in settings.warnings:
        log.warning(warning)
    if settings.access is not None and not settings.dev_email:
        log.info(
            "Cloudflare Access: team %s, %d allowed email(s), %d service token(s)",
            settings.access.issuer,
            len(settings.access.allowed_emails),
            len(settings.access.allowed_services),
        )
    uvicorn.run(
        create_app(settings),
        host=host,
        port=port,
        log_config=None,
        access_log=False,
        server_header=False,
    )

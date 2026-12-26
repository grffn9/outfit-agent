"""`outfit web`: the browser app, behind Cloudflare Access.

Startup fails closed: unless `APP_ENV=development`, the Access team domain, audience and email
allowlist plus `APP_SECRET_KEY` must all be set. Only in explicit development mode can
`DEV_AUTH_EMAIL` stand in for Access, and that is logged as a warning at startup.

Every request passes `access.AccessGuard` (who is this?) and then `csrf.CSRFGuard` (is this
write from our own page?) before any route runs. Pages are plain HTML with standard links and
forms, so they work without JavaScript.
"""

from __future__ import annotations

import asyncio
import html
import logging
import secrets
import threading
import weakref
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import available_timezones

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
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
from .config import project_root
from .csrf import FIELD as CSRF_FIELD
from .csrf import CSRFGuard, CSRFTokens
from .secrets_box import SecretBox, SecretError, SecretRedactingFilter
from .theme import APP_CSS, APP_CSS_VERSION, FONTS, MARK, PLAIN_CSS, STATIC
from .web_ai import (
    UNSUPPORTED_PROVIDER,
    HttpGetFn,
    ProviderCatalog,
    ProviderSpec,
    check_provider_key,
    key_format_warning,
    load_catalog,
    provider_label,
)
from .web_calendars import OAuthClient, Transport, oauth_clients_from_env
from .web_profile import ProfileClient, ProfilePost
from .web_store import (
    CLOCK_CHOICES,
    MAX_COLORS,
    MAX_FIT,
    MAX_LOCATION,
    MAX_NOTES,
    MAX_STYLE,
    PREFERENCE_FIELDS,
    UNIT_CHOICES,
    WARMTH_CHOICES,
    KeyChangedError,
    KeyNotFoundError,
    KeyValidationError,
    Preferences,
    PreferencesValidationError,
    StoredKey,
    UserContext,
    UserStorage,
    WebStorage,
    small_number,
)

log = logging.getLogger("outfit_agent.web")

UNREADABLE_KEY = "This key can't be read any more, so it isn't used. Replace it or remove it."

PRODUCTION = "production"
DEVELOPMENT = "development"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
MIN_SECRET = 32
MORNING_EVERY = 60.0  # seconds between passes of the morning-pick scheduler
ACCESS_COOKIE = "CF_Authorization"
REQUIRED_ACCESS = ("CF_ACCESS_TEAM_DOMAIN", "CF_ACCESS_AUD", "ALLOWED_EMAILS")
NOT_FOUND_HTML = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    f"<title>Not Found</title><style>{PLAIN_CSS}</style></head><body><h1>Not Found</h1>"
    "<p>The requested resource was not found. It may have been deleted, or the link may be "
    'incomplete.</p><p><a href="/">Go to the home page</a></p></body></html>'
).encode()
# The four main links, then everything behind "More". Pages under a link's path light it up.
MAIN_LINKS = (("/today", "Today"), ("/closet", "Closet"), ("/shop", "Shop"), ("/trips", "Trips"))
MORE_LINKS = (
    ("/closet/add", "Add item"),
    ("/with", "Items with me"),
    ("/history", "History"),
    ("/calendars", "Calendars"),
    ("/settings", "Settings"),
    ("/keys", "AI keys"),
)
REPORT_BUG_URL = "https://apps.griffinmunhall.com/report?app=outfit-agent"
# Line icons for the bottom bar on phones, on a 24px grid.
ICONS = {
    "/today": "M12 3v2M12 19v2M3 12h2M19 12h2M5.6 5.6 7 7M17 17l1.4 1.4M5.6 18.4 7 17M17 7l1.4-1.4"
    "M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0Z",
    "/closet": "M10 6.5a2 2 0 1 1 2.8 1.8c-.5.2-.8.7-.8 1.2V11M12 11l8.4 5.2c1 .6.5 2.3-.7 2.3H4.3"
    "c-1.2 0-1.7-1.7-.7-2.3L12 11Z",
    "/shop": "M5 8h14l1 12H4L5 8ZM9 10V7a3 3 0 0 1 6 0v3",
    "/trips": "M4 8h16v12H4V8ZM9 8V5h6v3M9 8v12M15 8v12",
    "more": "M5 12h.01M12 12h.01M19 12h.01",
}


class WebConfigError(ValueError):
    pass


@dataclass(frozen=True)
class WebSettings:
    app_env: str
    secret_key: str = field(repr=False)
    access: AccessSettings | None = None
    dev_email: str = ""
    warnings: tuple[str, ...] = ()
    data_dir: Path = Path("data/web")
    ephemeral_secret: bool = False
    calendar_clients: tuple[OAuthClient, ...] = ()  # read-only Google / Microsoft calendars
    base_url: str = ""  # APP_BASE_URL: the public origin for OAuth redirect URIs
    profile_url: str = ""  # AI_PROFILE_*: each person's own AI keys from a profile service
    profile_token: str = field(default="", repr=False)
    profile_page: str = ""  # where people edit their profile, for a link

    @property
    def logout_url(self) -> str:
        return self.access.logout_url if self.access and not self.dev_email else LOGOUT_PATH


def _is_web_address(text: str) -> bool:
    try:
        parts = urlsplit(text)
        return parts.scheme in ("https", "http") and bool(parts.hostname)
    except ValueError:
        return False


def load_settings(env: Mapping[str, str], root: Path | None = None) -> WebSettings:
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
    ephemeral_secret = False
    if not secret:
        if app_env != DEVELOPMENT:
            raise WebConfigError(
                "APP_SECRET_KEY is not set. Make one with: "
                'uv run python -c "import secrets; print(secrets.token_urlsafe(32))"'
            )
        secret = secrets.token_urlsafe(32)
        ephemeral_secret = True
        warnings.append(
            "APP_SECRET_KEY is not set: using a random key until this run ends; "
            "encrypted key persistence is disabled."
        )
    elif len(secret) < MIN_SECRET:
        raise WebConfigError(f"APP_SECRET_KEY must be at least {MIN_SECRET} characters long")

    try:
        calendar_clients = oauth_clients_from_env(env)
    except ValueError as e:
        raise WebConfigError(f"Calendar OAuth: {e}") from None

    base_url = get("APP_BASE_URL").rstrip("/")
    if base_url and (not _is_web_address(base_url) or urlsplit(base_url).query):
        raise WebConfigError(
            "APP_BASE_URL should be the app's public origin, e.g. https://app.example.com"
        )

    profile = {n: get(n) for n in ("AI_PROFILE_URL", "AI_PROFILE_TOKEN", "AI_PROFILE_PAGE")}
    if not (profile["AI_PROFILE_URL"] and profile["AI_PROFILE_TOKEN"]):
        if profile["AI_PROFILE_URL"] or profile["AI_PROFILE_TOKEN"]:
            warnings.append(
                "AI profiles are off: they need both AI_PROFILE_URL and AI_PROFILE_TOKEN."
            )
        profile = dict.fromkeys(profile, "")
    for name in ("AI_PROFILE_URL", "AI_PROFILE_PAGE"):
        if profile[name] and not _is_web_address(profile[name]):
            raise WebConfigError(f"{name} should be an http or https address")

    base_root = root or project_root()
    raw_data = get("OUTFIT_WEB_DATA")
    if raw_data:
        parsed_data = Path(raw_data).expanduser()
        data_dir = parsed_data if parsed_data.is_absolute() else base_root / parsed_data
    else:
        data_dir = base_root / "data" / "web"

    return WebSettings(
        app_env=app_env,
        secret_key=secret,
        access=access,
        dev_email=dev_email,
        warnings=tuple(warnings),
        data_dir=data_dir,
        ephemeral_secret=ephemeral_secret,
        calendar_clients=calendar_clients,
        base_url=base_url,
        profile_url=profile["AI_PROFILE_URL"],
        profile_token=profile["AI_PROFILE_TOKEN"],
        profile_page=profile["AI_PROFILE_PAGE"],
    )


# ---- pages -------------------------------------------------------------------------------

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def _e(text: str) -> str:
    return html.escape(text, quote=True)


def _current_link(path: str) -> str:
    """The navigation link a page belongs to: the longest one its path starts with."""
    if path.startswith("/outfits/"):
        return "/history"
    links = [href for href, _ in (*MAIN_LINKS, *MORE_LINKS)]
    return max((h for h in links if path == h or path.startswith(f"{h}/")), key=len, default="")


def _icon(name: str) -> str:
    path = ICONS.get(name)
    return (
        f'<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="{path}"/></svg>'
        if path
        else ""
    )


def _nav_links(links: tuple[tuple[str, str], ...], here: str) -> str:
    out = []
    for href, label in links:
        current = ' aria-current="true"' if href == here else ""
        out.append(f'<a href="{href}"{current}>{_icon(href)}{_e(label)}</a>')
    return "\n".join(out)


def identity_of(request: Request) -> Identity:
    identity = getattr(request.state, "identity", None)
    if not isinstance(identity, Identity):  # can't happen behind AccessGuard; fail closed
        raise RuntimeError("request reached a route without a verified identity")
    return identity


class Pages:
    def __init__(
        self,
        settings: WebSettings,
        tokens: CSRFTokens,
        storage: WebStorage,
        catalog: ProviderCatalog,
        http_get: HttpGetFn | None = None,
    ):
        self.settings = settings
        self.tokens = tokens
        self.storage = storage
        self.catalog = catalog
        self.http_get = http_get
        self.redactor = SecretRedactingFilter(settings.secret_key, settings.profile_token)
        # Ancestor logger filters do not run on propagated records. Install at the emitters.
        for name in (
            "outfit_agent",
            __name__,
            "outfit_agent.web_ai",
            "outfit_agent.web_profile",
            "outfit_agent.web_store",
            "outfit_agent.web_closet",
            "outfit_agent.web_closet_pages",
            "outfit_agent.web_outfits",
            "outfit_agent.web_outfit_pages",
            "outfit_agent.web_calendars",
            "outfit_agent.web_calendar_pages",
            "outfit_agent.web_shop",
            "outfit_agent.web_shop_pages",
            "outfit_agent.web_trips",
            "outfit_agent.web_trip_pages",
            "outfit_agent.access",
            "outfit_agent.csrf",
        ):
            logger = logging.getLogger(name)
            logger.addFilter(self.redactor)
            weakref.finalize(self, logger.removeFilter, self.redactor)
        form_targets = "'self'"
        if settings.access is not None:
            form_targets += f" {settings.access.issuer}"
        for client in settings.calendar_clients:  # "Connect" posts, then redirects to consent
            parts = urlsplit(client.spec.auth_url)
            form_targets += f" {parts.scheme}://{parts.netloc}"
        self.csp = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            f"frame-ancestors 'none'; base-uri 'none'; form-action {form_targets}"
        )

    def headers(self) -> dict[str, str]:
        return {**SECURITY_HEADERS, "Content-Security-Policy": self.csp}

    def render(
        self,
        request: Request,
        title: str,
        body: str,
        token: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        identity = identity_of(request)
        token = token or self.tokens.issue(identity)
        banner = ""
        if self.settings.dev_email:
            banner = (
                '<p class="dev" role="status">Development mode: Cloudflare Access is off '
                "and you are signed in from <code>DEV_AUTH_EMAIL</code>.</p>"
            )
        here = _current_link(request.url.path)
        main_links = _nav_links(MAIN_LINKS, here) if identity.is_user else ""
        more_links = _nav_links(MORE_LINKS, here) if identity.is_user else ""
        more_cls = "more here" if here in dict(MORE_LINKS) else "more"
        doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="csrf-token" content="{_e(token)}">
<title>{_e(title)} · Outfit Agent</title>
<link rel="icon" type="image/svg+xml" href="/static/icon.svg">
<link rel="stylesheet" href="/static/app.css?v={APP_CSS_VERSION}">
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
{banner}
<header class="bar">
<div class="bar-in">
<a class="brand" href="/">{MARK}Outfit Agent</a>
<nav class="tabs" aria-label="Main">
{main_links}
<details class="{more_cls}">
<summary>{_icon("more")}More</summary>
<div class="more-menu">
{more_links}
<span class="who">Signed in as <strong class="email">{_e(identity.label)}</strong></span>
<a href="{REPORT_BUG_URL}" target="_blank" rel="noopener">Report a bug</a>
<a href="{_e(self.settings.logout_url)}">Sign out</a>
</div>
</details>
</nav>
</div>
</header>
<main id="main">
{body}
</main>
</body>
</html>
"""
        return HTMLResponse(doc, status_code=status_code, headers=self.headers())

    def _user_storage(self, identity: Identity) -> UserStorage:
        return self.storage.for_user(identity)

    async def user_context(self, request: Request) -> UserContext:
        """The verified user's settings (location, country, units, clock, timezone, style),
        loaded once per request and kept on `request.state.user_context`."""
        cached = getattr(request.state, "user_context", None)
        if isinstance(cached, UserContext):
            return cached
        store = self._user_storage(identity_of(request))
        context = await run_in_threadpool(store.context)
        request.state.user_context = context
        return context

    def _model_datalist(self, keys: list[StoredKey]) -> str:
        options: dict[str, None] = {}
        for model in self.catalog.all_suggested_models():
            options.setdefault(model, None)
        for k in keys:
            if k.model:
                options.setdefault(k.model, None)
            for model in k.discovered_models:
                options.setdefault(model, None)
        items = "".join(f'<option value="{_e(m)}">' for m in options)
        return f'<datalist id="model-choices">{items}</datalist>'

    def _spec(self, provider: str) -> ProviderSpec | None:
        """A saved key's provider, or None once the catalog no longer has it."""
        try:
            return self.catalog.get(provider)
        except ValueError:
            return None

    def _provider_options(self, selected: str = "") -> str:
        parts = []
        if selected and all(p.id != selected for p in self.catalog.providers):
            parts.append('<option value="" selected disabled>Choose a provider</option>')
        for p in self.catalog.providers:
            sel = " selected" if p.id == selected else ""
            parts.append(f'<option value="{_e(p.id)}"{sel}>{_e(p.label)}</option>')
        return "".join(parts)

    def _render_keys_page(
        self,
        request: Request,
        keys: list[StoredKey],
        *,
        profile_html: str = "",
        notice_html: str = "",
        error_html: str = "",
        status_code: int = 200,
        selected_provider: str = "",
        entered_model: str = "",
    ) -> HTMLResponse:
        identity = identity_of(request)
        token = self.tokens.issue(identity)
        if not selected_provider and self.catalog.providers:
            selected_provider = self.catalog.providers[0].id

        if keys:
            cards: list[str] = []
            total = len(keys)
            for idx, item in enumerate(keys):
                spec = self._spec(item.provider)
                label = spec.label if spec else item.provider
                model_label = (
                    item.model or (spec.default_model if spec else "") or "Provider default"
                )
                if item.readable:
                    badge = self._status_badge(item.last_status)
                    key_text = f"<code>{_e(item.masked_key)}</code>"
                    detail = item.last_message
                    test_form = (
                        f'<form method="post" action="/keys/{_e(item.id)}/test">'
                        f'<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">'
                        '<button type="submit" class="secondary">Test</button></form>'
                        if spec
                        else ""
                    )
                    if spec is None:
                        detail = UNSUPPORTED_PROVIDER
                else:
                    badge = self._status_badge("unreadable")
                    key_text = "can't be read"
                    detail = UNREADABLE_KEY
                    test_form = ""
                status_detail = f'<p class="muted">{_e(detail)}</p>' if detail else ""
                up_form = (
                    f'<form method="post" action="/keys/{_e(item.id)}/move">'
                    f'<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">'
                    '<input type="hidden" name="direction" value="up">'
                    '<button type="submit" class="secondary">Move up</button></form>'
                    if idx > 0
                    else ""
                )
                down_form = (
                    f'<form method="post" action="/keys/{_e(item.id)}/move">'
                    f'<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">'
                    '<input type="hidden" name="direction" value="down">'
                    '<button type="submit" class="secondary">Move down</button></form>'
                    if idx < total - 1
                    else ""
                )
                cards.append(
                    f'<li class="key-item">'
                    f'<div class="key-head">'
                    f"<strong>#{idx + 1} · {_e(label)}</strong>"
                    f"{badge}"
                    f"</div>"
                    f'<p class="muted">Model: <code>{_e(model_label)}</code> · '
                    f"Key: {key_text}</p>"
                    f"{status_detail}"
                    f'<div class="actions">'
                    f"{test_form}{up_form}{down_form}"
                    f'<a class="btn secondary" href="/keys/{_e(item.id)}">'
                    f"{'Edit' if item.readable else 'Replace'}</a>"
                    f'<form method="post" action="/keys/{_e(item.id)}/delete">'
                    f'<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">'
                    f'<button type="submit" class="danger">Remove</button></form>'
                    f"</div></li>"
                )
            keys_block = f'<ol class="key-list">{"".join(cards)}</ol>'
        else:
            keys_block = (
                '<p class="empty">No personal provider keys saved yet. Add one below to use your '
                "own AI provider.</p>"
            )

        provider_notes = "".join(
            f"<li><strong>{_e(p.label)}</strong> (<code>{_e(p.placeholder)}</code>): "
            + (f"default <code>{_e(p.default_model)}</code>. " if p.default_model else "")
            + (
                f"Models: {', '.join(_e(m) for m in p.suggested_models)}. "
                if p.suggested_models
                else ""
            )
            + f'<a href="{_e(p.key_url)}" target="_blank" rel="noopener noreferrer">'
            f"Create key</a></li>"
            for p in self.catalog.providers
        )

        body = f"""<h1>AI keys</h1>

{notice_html}{error_html}
<section class="card" aria-labelledby="saved-keys">
<div class="card-head"><h2 id="saved-keys">Saved keys</h2>
<p class="muted">Tried in this order, first to last. Each key is encrypted before it is saved.</p>
</div>
{keys_block}
</section>
{profile_html}
<section class="card" aria-labelledby="add-key">
<h2 id="add-key">Add provider key</h2>
<form method="post" action="/keys">
<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">
<label for="provider">Provider</label>
<select id="provider" name="provider" required>
{self._provider_options(selected_provider)}
</select>
<label for="model">Model (optional)</label>
<input id="model" name="model" type="text" list="model-choices" value="{_e(entered_model)}"
 placeholder="Leave blank for provider default">
{self._model_datalist(keys)}
<label for="api_key">API key</label>
<input id="api_key" name="api_key" type="password" autocomplete="off" required
 placeholder="Paste your personal API key">
<div class="actions">
<button type="submit">Add key</button>
</div>
</form>
</section>
<section class="card" aria-labelledby="supported-providers">
<div class="card-head"><h2 id="supported-providers">Supported providers</h2>
<p class="muted">What each key looks like, and the model used unless you choose one.</p></div>
<ul class="provider-list">{provider_notes}</ul>
</section>
"""
        return self.render(request, "AI keys", body, token=token, status_code=status_code)

    async def _profile_section(self, store: UserStorage, keys: list[StoredKey]) -> str:
        """Which providers the person's AI profile adds; "" when profiles are off."""
        if store.profile is None:
            return ""
        found = await run_in_threadpool(store.profile_keys)
        here = {key.provider for key in keys if key.readable}
        if store.profile_down:
            body = (
                "<p>Your AI profile can't be reached right now. Until it can, only the keys "
                "saved here are used.</p>"
            )
        elif found:
            rows = "".join(
                f"<li><strong>{_e(provider_label(cred.provider, self.catalog))}</strong>"
                + (": your key saved here is used instead" if cred.provider in here else "")
                + "</li>"
                for cred in found
            )
            body = f'<ul class="provider-list">{rows}</ul>'
        else:
            body = "<p>Your AI profile has no keys this app can use.</p>"
        link = (
            f'<p><a class="btn secondary" href="{_e(self.settings.profile_page)}">'
            "Open your AI profile</a></p>"
            if self.settings.profile_page
            else ""
        )
        return f"""<section class="card" aria-labelledby="profile-keys">
<h2 id="profile-keys">From your AI profile</h2>
{body}
<p class="muted">A key saved here wins over your profile's key for the same provider. Keys saved
here are tried first, then your profile's.</p>
{link}
</section>"""

    @staticmethod
    def _status_badge(status: str) -> str:
        labels = {
            "accepted": ("Verified", "badge-accepted"),
            "refused": ("Refused", "badge-refused"),
            "unchecked": ("Unchecked", "badge-unchecked"),
            "unreadable": ("Unreadable", "badge-refused"),
        }
        text, cls = labels.get(status, ("Not tested", ""))
        extra = f" {cls}" if cls else ""
        return f'<span class="badge{extra}">{_e(text)}</span>'

    @staticmethod
    def _context_summary(context: UserContext) -> str:
        prefs = context.preferences
        place = (
            f"{_e(prefs.location)} ({_e(prefs.country)})"
            if prefs.location
            else "Not set yet: weather needs a ZIP or city."
        )
        units = dict(UNIT_CHOICES).get(prefs.units, prefs.units)
        return f"""<dl class="facts">
<div><dt>Location</dt><dd>{place}</dd></div>
<div><dt>Units</dt><dd>{_e(units)}</dd></div>
<div><dt>Local time</dt><dd>{_e(context.format_time(context.now()))}
({_e(prefs.timezone)})</dd></div>
<div><dt>Morning pick</dt><dd>{_e(context.format_time(context.morning))}</dd></div>
<div><dt>Style</dt><dd>{_e(prefs.style) or "No style set"}</dd></div>
</dl>"""

    @staticmethod
    def _options(choices: tuple[tuple[str, str], ...], selected: str) -> str:
        return "".join(
            f'<option value="{_e(value)}"{" selected" if value == selected else ""}>'
            f"{_e(label)}</option>"
            for value, label in choices
        )

    def _render_settings_page(
        self,
        request: Request,
        context: UserContext,
        values: Mapping[str, str],
        *,
        notice_html: str = "",
        errors: Mapping[str, str] | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        identity = identity_of(request)
        token = self.tokens.issue(identity)
        errors = errors or {}

        def v(name: str) -> str:
            return _e(values.get(name, ""))

        def err(name: str) -> str:
            if name not in errors:
                return ""
            return f'<p class="field-error" id="{name}-error">{_e(errors[name])}</p>'

        def described(name: str, hint: str = "") -> str:
            ids = " ".join(x for x in (hint, f"{name}-error" if name in errors else "") if x)
            invalid = ' aria-invalid="true"' if name in errors else ""
            return (f' aria-describedby="{ids}"' if ids else "") + invalid

        error_html = ""
        if errors:
            items = "".join(
                f'<li><a href="#{_e(FORM_FIELD.get(name, name))}">{_e(message)}</a></li>'
                for name, message in errors.items()
            )
            error_html = (
                '<section class="card err" role="alert" aria-labelledby="settings-errors">'
                '<h2 id="settings-errors">Settings were not saved</h2>'
                f"<ul>{items}</ul></section>"
            )
        zones = "".join(f'<option value="{_e(z)}">' for z in _timezone_names())
        saved = context.preferences.updated
        saved_html = (
            f'<p class="muted">Last saved {_e(context.format_datetime(saved))}.</p>'
            if saved
            else ""
        )
        body = f"""<h1>Settings</h1>
{notice_html}{error_html}
<section class="card" aria-labelledby="current">
<h2 id="current">Right now</h2>
{self._context_summary(context)}
{saved_html}
</section>
<form method="post" action="/settings" class="settings" novalidate>
<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">
<fieldset>
<legend>Location</legend>
<div class="fields">
<div class="field">
<label for="location">ZIP, postal code or city</label>
<input id="location" name="location" type="text" value="{v("location")}"
 maxlength="{MAX_LOCATION}" autocomplete="postal-code" placeholder="A ZIP code or a city name"
{described("location", "location-hint")}>
<p class="muted" id="location-hint">Used to look up your weather.</p>
{err("location")}
</div>
<div class="field">
<label for="country">Country (two-letter code)</label>
<input id="country" name="country" type="text" value="{v("country")}" maxlength="2"
 autocomplete="country" placeholder="US"{described("country")}>
{err("country")}
</div>
</div>
</fieldset>
<fieldset>
<legend>Units and time</legend>
<div class="fields">
<div class="field">
<label for="units">Units</label>
<select id="units" name="units"{described("units")}>
{self._options(UNIT_CHOICES, values.get("units", ""))}
</select>
{err("units")}
</div>
<div class="field">
<label for="clock">Clock format</label>
<select id="clock" name="clock"{described("clock")}>
{self._options(CLOCK_CHOICES, values.get("clock", ""))}
</select>
{err("clock")}
</div>
<div class="field">
<label for="timezone">Timezone</label>
<input id="timezone" name="timezone" type="text" list="timezone-choices"
 value="{v("timezone")}" maxlength="64" placeholder="e.g. America/New_York"
 autocomplete="off"{described("timezone", "timezone-hint")}>
<datalist id="timezone-choices">{zones}</datalist>
<p class="muted" id="timezone-hint">An IANA name such as America/New_York or Europe/London.</p>
{err("timezone")}
</div>
<div class="field">
<label for="morning_time">Local morning time</label>
<input id="morning_time" name="morning_time" type="time" value="{v("morning_time")}"
{described("morning_time", "morning-hint")}>
<p class="muted" id="morning-hint">When your daily outfit should be ready.</p>
{err("morning_time")}
</div>
</div>
</fieldset>
<fieldset>
<legend>Style</legend>
<div class="fields">
<div class="field">
<label for="style">Style</label>
<input id="style" name="style" type="text" value="{v("style")}" maxlength="{MAX_STYLE}"
 placeholder="e.g. minimalist"{described("style")}>
{err("style")}
</div>
<div class="field">
<label for="fit">Fit</label>
<input id="fit" name="fit" type="text" value="{v("fit")}" maxlength="{MAX_FIT}"
 placeholder="e.g. slim through the shoulders"{described("fit")}>
{err("fit")}
</div>
<div class="field">
<label for="warmth">Warmth preference</label>
<select id="warmth" name="warmth"{described("warmth")}>
{self._options(WARMTH_CHOICES, values.get("warmth", ""))}
</select>
{err("warmth")}
</div>
<div class="field">
<label for="colors">Colors you like</label>
<input id="colors" name="colors" type="text" value="{v("colors")}" maxlength="{MAX_COLORS}"
 placeholder="e.g. black, grey, rust"{described("colors")}>
{err("colors")}
</div>
<div class="field wide">
<label for="style_notes">Style notes</label>
<textarea id="style_notes" name="style_notes" maxlength="{MAX_NOTES}"
 placeholder="Anything the stylist should know, e.g. no wool next to skin"
{described("notes")}>{v("notes")}</textarea>
{err("notes")}
</div>
</div>
</fieldset>
<div class="actions">
<button type="submit">Save settings</button>
</div>
</form>
<section class="card" aria-labelledby="calendar-settings">
<h2 id="calendar-settings">Calendars</h2>
<p>Your events help pick the right outfit. <a href="/calendars">Manage your calendars</a>.</p>
</section>
"""
        return self.render(request, "Settings", body, token=token, status_code=status_code)

    async def settings_page(self, request: Request) -> Response:
        identity = identity_of(request)
        if not identity.is_user or _targets_other_user(identity, request.query_params):
            return forbidden()
        context = await self.user_context(request)
        notice = request.query_params.get("notice", "").strip()
        notice_html = (
            '<p class="card ok" role="status">Settings saved.</p>' if notice == "saved" else ""
        )
        values = _preference_values(context.preferences)
        return self._render_settings_page(request, context, values, notice_html=notice_html)

    async def settings_save(self, request: Request) -> Response:
        identity = identity_of(request)
        if not identity.is_user:
            return forbidden()
        form = await request.form()
        try:
            if _targets_other_user(identity, form, request.query_params):
                return forbidden()
            raw: dict[str, str] = {}
            for name in PREFERENCE_FIELDS:
                value = form.get(FORM_FIELD.get(name, name))
                if isinstance(value, str):
                    raw[name] = value
        finally:
            await form.close()

        store = self._user_storage(identity)
        try:
            await run_in_threadpool(store.save_preferences, raw)
        except PreferencesValidationError as e:
            context = await self.user_context(request)
            values = {**_preference_values(context.preferences), **raw}
            return self._render_settings_page(
                request, context, values, errors=e.errors, status_code=422
            )
        return RedirectResponse("/settings?notice=saved", status_code=303, headers=SECURITY_HEADERS)

    def _secret_required_response(self, request: Request) -> Response:
        if request.method == "DELETE":
            return JSONResponse(
                {"error": "APP_SECRET_KEY is required to manage encrypted keys."},
                status_code=503,
                headers=SECURITY_HEADERS,
            )
        body = """<h1>Personal AI keys</h1>
<section class="card err" role="alert" aria-labelledby="secret-required">
<h2 id="secret-required">Encryption secret required</h2>
<p><code>APP_SECRET_KEY</code> is not set. Development mode is using a temporary key for this
run, so encrypted provider keys cannot be saved or decrypted across restarts.</p>
<p>Set a stable <code>APP_SECRET_KEY</code> in <code>.env</code> (for example with
<code>uv run python -c "import secrets; print(secrets.token_urlsafe(32))"</code>) and restart
the server.</p>
<p><a class="btn secondary" href="/">Back to home</a></p>
</section>
"""
        return self.render(request, "Encryption secret required", body, status_code=503)

    async def keys_index(self, request: Request) -> Response:
        identity = identity_of(request)
        if not identity.is_user:
            return forbidden()
        if self.settings.ephemeral_secret:
            return self._secret_required_response(request)
        store = self._user_storage(identity)
        keys = await run_in_threadpool(store.list_keys)
        notice = request.query_params.get("notice", "").strip()
        key_id = request.query_params.get("key")
        item = None
        if key_id is not None or notice == "tested":
            item = next((key for key in keys if key.id == key_id), None)
            if item is None:
                return not_found()
        notice_html = self._notice_banner(notice, item)
        profile_html = await self._profile_section(store, keys)
        return self._render_keys_page(
            request, keys, profile_html=profile_html, notice_html=notice_html
        )

    def _notice_banner(self, notice: str, match: StoredKey | None) -> str:
        if notice == "added":
            return '<p class="card ok" role="status">Provider key saved (encrypted at rest).</p>'
        if notice == "added_warn":
            return (
                '<p class="card note" role="status">Provider key saved (encrypted at rest). '
                "Note: the key did not match that provider's usual format; click Test to verify "
                "it.</p>"
            )
        if notice == "updated":
            return '<p class="card ok" role="status">Provider key updated.</p>'
        if notice == "reordered":
            return '<p class="card ok" role="status">Provider fallback order updated.</p>'
        if notice == "removed":
            return '<p class="card ok" role="status">Provider key removed.</p>'
        if notice == "unreadable":
            return (
                '<p class="card err" role="alert">That key can\'t be read, so it was not tested. '
                "Replace it or remove it.</p>"
            )
        if notice == "tested" and match:
            spec = self._spec(match.provider)
            css_cls = (
                "ok"
                if match.last_status == "accepted"
                else ("err" if match.last_status == "refused" else "note")
            )
            role = "alert" if match.last_status == "refused" else "status"
            return (
                f'<p class="card {css_cls}" role="{role}">'
                f"<strong>{_e(spec.label if spec else match.provider)}:</strong> "
                f"{_e(match.last_message)}</p>"
            )
        return ""

    async def keys_add(self, request: Request) -> Response:
        identity = identity_of(request)
        if not identity.is_user:
            return forbidden()
        if self.settings.ephemeral_secret:
            return self._secret_required_response(request)
        form = await request.form()
        try:
            provider = str(form.get("provider") or "")
            model = str(form.get("model") or "")
            api_key = str(form.get("api_key") or "")
        finally:
            await form.close()

        store = self._user_storage(identity)
        try:
            with self.redactor.protect(api_key.strip()):
                saved = await run_in_threadpool(store.add_key, provider, api_key, model)
                warn = key_format_warning(saved.provider, api_key, self.catalog)
        except KeyValidationError as e:
            keys = await run_in_threadpool(store.list_keys)
            err = f'<p class="card err" role="alert">{_e(str(e))}</p>'
            return self._render_keys_page(
                request,
                keys,
                profile_html=await self._profile_section(store, keys),
                error_html=err,
                status_code=422,
                selected_provider=provider,
                entered_model=model,
            )

        target = "/keys?notice=added_warn" if warn else "/keys?notice=added"
        return RedirectResponse(target, status_code=303, headers=SECURITY_HEADERS)

    async def keys_detail(self, request: Request) -> Response:
        identity = identity_of(request)
        if not identity.is_user:
            return forbidden()
        if self.settings.ephemeral_secret:
            return self._secret_required_response(request)
        key_id = request.path_params.get("key_id", "")
        store = self._user_storage(identity)
        try:
            item = await run_in_threadpool(store.get_key, key_id)
            keys = await run_in_threadpool(store.list_keys)
        except KeyNotFoundError:
            return not_found()
        return self._render_edit_page(request, item, keys)

    def _render_edit_page(
        self,
        request: Request,
        item: StoredKey,
        keys: list[StoredKey],
        *,
        error_html: str = "",
        status_code: int = 200,
    ) -> HTMLResponse:
        identity = identity_of(request)
        token = self.tokens.issue(identity)
        spec = self._spec(item.provider)
        label = spec.label if spec else item.provider
        default_hint = f" ({_e(spec.default_model)})" if spec and spec.default_model else ""
        pos_options = "".join(
            f'<option value="{n}"{" selected" if n == item.position else ""}>#{n}</option>'
            for n in range(1, max(1, len(keys)) + 1)
        )
        if spec is None:
            current = _e(UNSUPPORTED_PROVIDER)
        elif item.readable:
            current = f"Current key: <code>{_e(item.masked_key)}</code>"
        else:
            current = _e(UNREADABLE_KEY)
        if spec and item.readable:
            key_label = "Replace API key (optional)"
            key_attrs = 'placeholder="Leave blank to keep existing encrypted key"'
            test_form = f"""<form method="post" action="/keys/{_e(item.id)}/test">
<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">
<button type="submit" class="secondary">Test key</button>
</form>
"""
        else:
            key_label = "New API key"
            key_attrs = 'required placeholder="Paste your personal API key"'
            test_form = ""
        body = f"""<a class="crumb" href="/keys">Back to AI keys</a>
<h1>Edit {_e(label)} key</h1>
{error_html}
<section class="card" aria-labelledby="edit-key">
<div class="card-head"><h2 id="edit-key">Key details</h2>
<p class="muted">{current} · Priority #{item.position}</p>
</div>
<form method="post" action="/keys/{_e(item.id)}">
<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">
<label for="provider">Provider</label>
<select id="provider" name="provider" required>
{self._provider_options(item.provider)}
</select>
<label for="model">Model (optional)</label>
<input id="model" name="model" type="text" list="model-choices" value="{_e(item.model)}"
 placeholder="Leave blank for provider default{default_hint}">
{self._model_datalist(keys)}
<label for="position">Priority order</label>
<select id="position" name="position">
{pos_options}
</select>
<label for="api_key">{key_label}</label>
<input id="api_key" name="api_key" type="password" autocomplete="off" value=""
 {key_attrs}>
<div class="actions">
<button type="submit">Save changes</button>
</div>
</form>
<div class="actions">
{test_form}<form method="post" action="/keys/{_e(item.id)}/delete">
<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">
<button type="submit" class="danger">Remove key</button>
</form>
</div>
</section>
"""
        return self.render(request, f"Edit {label} key", body, token=token, status_code=status_code)

    async def keys_update(self, request: Request) -> Response:
        identity = identity_of(request)
        if not identity.is_user:
            return forbidden()
        if self.settings.ephemeral_secret:
            return self._secret_required_response(request)
        key_id = request.path_params.get("key_id", "")
        store = self._user_storage(identity)
        try:
            existing = await run_in_threadpool(store.get_key, key_id)
        except KeyNotFoundError:
            return not_found()

        form = await request.form()
        try:
            provider = form.get("provider")
            model = form.get("model")
            api_key = form.get("api_key")
            raw_pos = str(form.get("position") or "").strip()
        finally:
            await form.close()

        pos: int | None = None
        if raw_pos:
            pos = small_number(raw_pos)
            if pos is None:
                keys = await run_in_threadpool(store.list_keys)
                err = '<p class="card err" role="alert">Position must be a positive number.</p>'
                return self._render_edit_page(
                    request, existing, keys, error_html=err, status_code=422
                )

        new_secret = str(api_key) if isinstance(api_key, str) else None
        try:
            with self.redactor.protect((new_secret or "").strip()):
                await run_in_threadpool(
                    store.update_key,
                    key_id,
                    provider=str(provider) if isinstance(provider, str) else None,
                    model=str(model) if isinstance(model, str) else None,
                    api_key=new_secret,
                    position=pos,
                )
        except KeyNotFoundError:
            return not_found()
        except KeyValidationError as e:
            keys = await run_in_threadpool(store.list_keys)
            err = f'<p class="card err" role="alert">{_e(str(e))}</p>'
            return self._render_edit_page(request, existing, keys, error_html=err, status_code=422)

        return RedirectResponse("/keys?notice=updated", status_code=303, headers=SECURITY_HEADERS)

    async def keys_test(self, request: Request) -> Response:
        identity = identity_of(request)
        if not identity.is_user:
            return forbidden()
        if self.settings.ephemeral_secret:
            return self._secret_required_response(request)
        key_id = request.path_params.get("key_id", "")
        store = self._user_storage(identity)
        try:
            credential = await run_in_threadpool(store.decrypt_key, key_id)
            with self.redactor.protect(credential.plaintext):
                result = await run_in_threadpool(
                    check_provider_key,
                    credential.provider,
                    credential.plaintext,
                    catalog=self.catalog,
                    http_get=self.http_get,
                )
                await run_in_threadpool(store.record_test_result, credential, result)
        except KeyNotFoundError:
            return not_found()
        except SecretError:
            return RedirectResponse(
                "/keys?notice=unreadable", status_code=303, headers=SECURITY_HEADERS
            )
        except KeyChangedError:
            return self.render(
                request,
                "Provider key changed",
                '<p>The key changed during verification. <a href="/keys">Return to AI keys</a> '
                "to test the current key.</p>",
                status_code=409,
            )
        return RedirectResponse(
            f"/keys?notice=tested&key={key_id}",
            status_code=303,
            headers=SECURITY_HEADERS,
        )

    async def keys_move(self, request: Request) -> Response:
        identity = identity_of(request)
        if not identity.is_user:
            return forbidden()
        if self.settings.ephemeral_secret:
            return self._secret_required_response(request)
        key_id = request.path_params.get("key_id", "")
        form = await request.form()
        try:
            direction = str(form.get("direction") or "").strip().lower() or None
            raw_pos = str(form.get("position") or "").strip()
        finally:
            await form.close()

        position = small_number(raw_pos)
        store = self._user_storage(identity)
        try:
            await run_in_threadpool(store.move_key, key_id, direction=direction, position=position)
        except KeyNotFoundError:
            return not_found()
        except KeyValidationError as e:
            keys = await run_in_threadpool(store.list_keys)
            err = f'<p class="card err" role="alert">{_e(str(e))}</p>'
            return self._render_keys_page(
                request,
                keys,
                profile_html=await self._profile_section(store, keys),
                error_html=err,
                status_code=422,
            )

        return RedirectResponse("/keys?notice=reordered", status_code=303, headers=SECURITY_HEADERS)

    async def keys_delete(self, request: Request) -> Response:
        identity = identity_of(request)
        if not identity.is_user:
            return forbidden()
        if self.settings.ephemeral_secret:
            return self._secret_required_response(request)
        key_id = request.path_params.get("key_id", "")
        store = self._user_storage(identity)
        try:
            await run_in_threadpool(store.delete_key, key_id)
        except KeyNotFoundError:
            return not_found()
        if request.method == "DELETE":
            return JSONResponse({"deleted": key_id}, headers=SECURITY_HEADERS)
        return RedirectResponse("/keys?notice=removed", status_code=303, headers=SECURITY_HEADERS)

    async def health(self, request: Request) -> Response:
        identity_of(request)
        return JSONResponse({"status": "ok"}, headers=SECURITY_HEADERS)

    async def stylesheet(self, request: Request) -> Response:
        return Response(
            APP_CSS,
            media_type="text/css",
            headers={**SECURITY_HEADERS, "Cache-Control": "private, max-age=300"},
        )

    async def icon(self, request: Request) -> Response:
        return FileResponse(
            STATIC / "icon.svg",
            media_type="image/svg+xml",
            headers={**SECURITY_HEADERS, "Cache-Control": "private, max-age=86400"},
        )

    async def font(self, request: Request) -> Response:
        name = request.path_params["name"]
        if name not in FONTS:
            return not_found()
        return FileResponse(
            STATIC / "fonts" / name,
            media_type="font/woff2",
            headers={**SECURITY_HEADERS, "Cache-Control": "private, max-age=86400"},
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


FORM_FIELD = {"notes": "style_notes"}  # preference name -> form control name, where they differ
_TARGET_USER_FIELDS = ("owner", "email", "user", "user_id", "owner_id")


def _targets_other_user(identity: Identity, *sources: Mapping[str, object]) -> bool:
    """True when request input explicitly names a user other than ``identity``."""
    allowed = {identity.email, identity.key}
    for source in sources:
        getlist = getattr(source, "getlist", None)
        for param in _TARGET_USER_FIELDS:
            values = getlist(param) if callable(getlist) else [source.get(param)]
            for value in values:
                if isinstance(value, str) and value.strip():
                    if value.strip().casefold() not in allowed:
                        return True
    return False


def _preference_values(prefs: Preferences) -> dict[str, str]:
    return {name: str(getattr(prefs, name)) for name in PREFERENCE_FIELDS}


_TIMEZONES: tuple[str, ...] = ()


def _timezone_names() -> tuple[str, ...]:
    global _TIMEZONES
    if not _TIMEZONES:
        _TIMEZONES = tuple(
            sorted(z for z in available_timezones() if "/" in z and not z.startswith("Etc/"))
        ) + ("UTC",)
    return _TIMEZONES


def forbidden() -> Response:
    return Response(
        FORBIDDEN_HTML, status_code=403, media_type="text/html", headers=SECURITY_HEADERS
    )


def not_found() -> Response:
    return Response(
        NOT_FOUND_HTML, status_code=404, media_type="text/html", headers=SECURITY_HEADERS
    )


def create_app(
    settings: WebSettings,
    verifier: AccessVerifier | None = None,
    *,
    http_get: HttpGetFn | None = None,
    catalog: ProviderCatalog | None = None,
    llm_post: Callable[..., bytes] | None = None,
    weather_get: Callable[..., object] | None = None,
    calendar_fetch: Transport | None = None,
    link_check: Callable[[str, str, str], str] | None = None,
    profile_post: ProfilePost | None = None,
    morning_every: float | None = None,
    shutdown_grace: float | None = None,
) -> ASGIApp:
    """The ASGI app: AccessGuard -> CSRFGuard -> routes. Tests pass a verifier with fake keys,
    a fake `http_get` for key checks, a fake `llm_post` for model calls and a fake
    `weather_get` for Open-Meteo (daily picks and trips) and a fake `calendar_fetch` for
    calendar feeds, OAuth token endpoints and calendar APIs, and a fake `link_check` for
    shopping product links, and a fake `profile_post` for the AI profile service. With
    `morning_every` (seconds), a background thread makes each user's morning pick while the
    server runs (`run` turns it on); on shutdown the app waits up to `shutdown_grace` seconds
    (default `web_outfits.SHUTDOWN_GRACE`) for them."""
    # These import this module, so not at the top.
    from .web_calendar_pages import CalendarPages
    from .web_calendars import Calendars
    from .web_closet_pages import ClosetPages
    from .web_home import HomePage
    from .web_outfit_pages import OutfitPages
    from .web_outfits import SHUTDOWN_GRACE, Outfits
    from .web_shop import Shopping
    from .web_shop_pages import ShopPages
    from .web_trip_pages import TripPages
    from .web_trips import Trips

    shutdown_grace = SHUTDOWN_GRACE if shutdown_grace is None else shutdown_grace

    resolved_catalog = catalog or load_catalog()
    storage = WebStorage(
        settings.data_dir,
        SecretBox(settings.secret_key),
        catalog=resolved_catalog,
        profile=(
            ProfileClient(settings.profile_url, settings.profile_token, post=profile_post)
            if settings.profile_url
            else None
        ),
    )
    tokens = CSRFTokens(settings.secret_key)
    pages = Pages(
        settings,
        tokens,
        storage,
        resolved_catalog,
        http_get=http_get,
    )
    closet = ClosetPages(pages, llm_post=llm_post)
    calendars = Calendars(
        settings.calendar_clients, transport=calendar_fetch, redactor=pages.redactor
    )
    outfits = Outfits(
        storage,
        resolved_catalog,
        weather_get=weather_get,
        llm_post=llm_post,
        redactor=pages.redactor,
        calendars=calendars,
        # The scheduler picks only for accounts that could still sign in right now.
        allowed_emails=(
            {settings.dev_email}
            if settings.dev_email
            else settings.access.allowed_emails
            if settings.access
            else set()
        ),
    )
    outfit_pages = OutfitPages(pages, outfits)
    calendar_pages = CalendarPages(pages, calendars)
    shop_pages = ShopPages(
        pages,
        Shopping(
            storage,
            resolved_catalog,
            llm_post=llm_post,
            link_check=link_check,
            redactor=pages.redactor,
        ),
    )

    trips = Trips(
        storage,
        resolved_catalog,
        weather_get=weather_get,
        llm_post=llm_post,
        redactor=pages.redactor,
    )
    trip_pages = TripPages(pages, trips)
    home = HomePage(pages, outfits, trips, calendars)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        stop = threading.Event()
        outfits.start()
        if morning_every:
            threading.Thread(
                target=outfits.loop, args=(stop, morning_every), name="morning-picks", daemon=True
            ).start()
        try:
            yield
        finally:
            stop.set()
            # Queue nothing more, start no new provider requests, and wait a bounded time for
            # running picks off the event loop; their daemon threads can't delay exit after.
            await asyncio.to_thread(outfits.close, shutdown_grace)

    async def unknown_page(_request: Request, _error: Exception) -> Response:
        return not_found()

    routes = Starlette(
        lifespan=lifespan,
        exception_handlers={404: unknown_page},
        routes=[
            Route("/", home.home, methods=["GET"]),
            Route("/settings", pages.settings_page, methods=["GET"]),
            Route("/settings", pages.settings_save, methods=["POST"]),
            Route("/keys", pages.keys_index, methods=["GET"]),
            Route("/keys", pages.keys_add, methods=["POST"]),
            Route("/keys/{key_id}", pages.keys_detail, methods=["GET"]),
            Route("/keys/{key_id}", pages.keys_update, methods=["POST"]),
            Route("/keys/{key_id}", pages.keys_delete, methods=["DELETE"]),
            Route("/keys/{key_id}/test", pages.keys_test, methods=["POST"]),
            Route("/keys/{key_id}/move", pages.keys_move, methods=["POST"]),
            Route("/keys/{key_id}/delete", pages.keys_delete, methods=["POST"]),
            Route("/health", pages.health, methods=["GET"]),
            Route("/static/app.css", pages.stylesheet, methods=["GET"]),
            Route("/static/icon.svg", pages.icon, methods=["GET"]),
            Route("/static/fonts/{name}", pages.font, methods=["GET"]),
            Route("/signout", pages.signout, methods=["POST"]),
            Route(LOGOUT_PATH, pages.access_logout, methods=["GET"]),
            *closet.routes(),
            *outfit_pages.routes(),
            *calendar_pages.routes(),
            *shop_pages.routes(),
            *trip_pages.routes(),
        ],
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
        create_app(settings, morning_every=MORNING_EVERY),
        host=host,
        port=port,
        log_config=None,
        access_log=False,
        server_header=False,
    )

"""Calendar pages for `outfit web`: connect Google Calendar or Microsoft Outlook read-only,
finish (or cancel) their consent callbacks, choose which of an account's calendars count, add a
private ICS link, upload an `.ics` file, and remove or disconnect any of them.

Every route runs behind the same Access and CSRF guards as the rest of the app (see `web.py`),
including the OAuth callbacks, whose `state` must have been issued to the signed-in user for that
provider (`web_calendars.UserCalendars.finish_oauth`). Sources are addressed by random IDs in
the user's own database, so another user's source is a 404 here, and a request naming another
user is a 403. Saved links and tokens are only ever shown masked.
"""

from __future__ import annotations

from collections.abc import Mapping

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from .csrf import FIELD as CSRF_FIELD
from .web import (
    SECURITY_HEADERS,
    Pages,
    _e,
    _targets_other_user,
    forbidden,
    identity_of,
    log,
    not_found,
)
from .web_calendars import (
    GOOGLE,
    MAX_CHOSEN,
    MAX_LABEL,
    MAX_UPLOAD,
    MAX_URL,
    MICROSOFT,
    AccountCalendar,
    CalendarInputError,
    CalendarNotFoundError,
    Calendars,
    CalendarSource,
    OAuthError,
    OAuthStateError,
    UserCalendars,
    provider_spec,
)

PROVIDERS = (GOOGLE, MICROSOFT)
CONNECT_LABELS = {GOOGLE: "Connect Google Calendar", MICROSOFT: "Connect Microsoft Outlook"}
NOTICES = {
    "connected": "Calendar connected with read-only access. Events on its main calendar now go "
    "into your picks; use Choose calendars to add others.",
    "chosen": "Calendars saved. Picks now read only the ones you ticked in that account.",
    "cancelled": "Connection cancelled; nothing was saved.",
    "added": "Calendar link saved (encrypted). Its events now go into your picks.",
    "uploaded": "Calendar file uploaded. Its events now go into your picks.",
    "removed": "Calendar removed. Its events are no longer imported.",
    "disconnected": "Calendar disconnected and its saved tokens deleted. Nothing more is imported.",
}
STATUS_BADGES = {
    "ok": ("Working", "badge-accepted"),
    "error": ("Couldn't read", "badge-refused"),
}


def _notice(request: Request) -> str:
    key = request.query_params.get("notice", "")
    text = NOTICES.get(key)
    if key == "added_warn":
        text = (
            "Calendar link saved (encrypted), but it couldn't be read just now; see below. "
            "Picks will keep trying it."
        )
        return f'<p class="card note" role="status">{_e(text)}</p>'
    return f'<p class="card ok" role="status">{_e(text)}</p>' if text else ""


def _error_card(message: str, title: str = "Not done") -> str:
    return (
        '<section class="card err" role="alert" aria-labelledby="calendar-error">'
        f'<h2 id="calendar-error">{_e(title)}</h2><p>{_e(message)}</p></section>'
    )


class CalendarPages:
    def __init__(self, pages: Pages, calendars: Calendars):
        self.pages = pages
        self.calendars = calendars

    # ---- helpers -----------------------------------------------------------------------------

    def _user(self, request: Request) -> UserCalendars | None:
        identity = identity_of(request)
        if not identity.is_user:
            return None
        return self.calendars.for_user(self.pages.storage.for_user(identity))

    def _other_user(self, request: Request, *sources: Mapping[str, object]) -> bool:
        return _targets_other_user(identity_of(request), request.query_params, *sources)

    def _csrf(self, token: str) -> str:
        return f'<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">'

    @staticmethod
    def _redirect(url: str) -> Response:
        return RedirectResponse(url, status_code=303, headers=SECURITY_HEADERS)

    def redirect_uri(self, request: Request, provider: str) -> str:
        base = self.pages.settings.base_url or str(request.base_url).rstrip("/")
        return f"{base}/oauth/{provider}/callback"

    # ---- the page ----------------------------------------------------------------------------

    def _connect_section(self, token: str) -> str:
        # Each provider's form posts to /connect/<provider>, and only its own name appears in it.
        forms = []
        for provider in PROVIDERS:
            label = provider_spec(provider).label
            if self.calendars.configured(provider):
                forms.append(
                    f'<form method="post" action="/connect/{provider}">{self._csrf(token)}'
                    f'<button type="submit">{_e(CONNECT_LABELS[provider])}</button></form>'
                )
            else:
                forms.append(
                    f'<p class="muted">{_e(label)} isn\'t set up on this server yet (the operator '
                    "adds its OAuth client ID and secret).</p>"
                )
        return f"""<section class="card" aria-labelledby="connect">
<h2 id="connect">Connect a calendar account</h2>
<p>You sign in with the calendar's own page and allow <strong>read-only</strong> access. This
app can only read your events; it can never add, change or delete them. The access tokens are
encrypted on this server, and disconnecting deletes them.</p>
<div class="actions">{"".join(forms)}</div>
</section>"""

    @staticmethod
    def _source_item(source: CalendarSource, csrf: str) -> str:
        text, cls = STATUS_BADGES.get(source.status, ("Not read yet", "badge-unchecked"))
        badge = f'<span class="badge {cls}">{_e(text)}</span>'
        details = [f"<div><dt>Type</dt><dd>{_e(source.kind_label)}</dd></div>"]
        if source.masked:
            what = "Saved link" if source.kind == "ics_url" else "Saved token"
            details.append(f"<div><dt>{what}</dt><dd><code>{_e(source.masked)}</code></dd></div>")
        choose = ""
        if source.is_oauth:
            names = ", ".join(source.chosen) or "Main calendar only"
            details.append(f"<div><dt>Calendars read</dt><dd>{_e(names)}</dd></div>")
            choose = (
                f'<a class="btn secondary" href="/calendars/{_e(source.id)}/choose">'
                "Choose calendars</a>"
            )
        if source.message:
            details.append(f"<div><dt>Last check</dt><dd>{_e(source.message)}</dd></div>")
        button = "Disconnect" if source.is_oauth else "Remove"
        return (
            '<li class="key-item">'
            f'<div class="key-head"><strong>{_e(source.name)}</strong>{badge}</div>'
            f'<dl class="facts">{"".join(details)}</dl>'
            f'<div class="actions">{choose}'
            f'<form method="post" action="/calendars/{_e(source.id)}/remove">'
            f'{csrf}<button type="submit" class="danger">{button}</button></form></div></li>'
        )

    def _render(
        self,
        request: Request,
        sources: list[CalendarSource],
        *,
        error: str = "",
        entered_label: str = "",
        status_code: int = 200,
    ) -> Response:
        token = self.pages.tokens.issue(identity_of(request))
        csrf = self._csrf(token)
        if sources:
            items = "".join(self._source_item(s, csrf) for s in sources)
            listing = f'<ul class="key-list">{items}</ul>'
        else:
            listing = (
                '<p class="empty">No calendars yet. Picks treat every day as free until you add '
                "one.</p>"
            )
        body = f"""<div class="page-head"><div><h1>Your calendars</h1>
<p>Picks read the day's events, because a gym class or a formal dinner changes what to wear.
Event titles and places are shown on your picks.</p></div></div>
{_notice(request)}{_error_card(error) if error else ""}
<section class="card" aria-labelledby="saved">
<h2 id="saved">Saved calendars</h2>
{listing}
</section>
{self._connect_section(token)}
<section class="card" aria-labelledby="add-link">
<div class="card-head"><h2 id="add-link">Add a private ICS link</h2>
<p class="muted">Most calendars give you a secret address to subscribe to. It is encrypted on
this server and only its host is ever shown or logged. Google: Settings, your calendar,
Integrate calendar, "Secret address in iCal format". Outlook.com: Settings, Calendar, Shared
calendars, Publish a calendar, ICS link.</p></div>
<form method="post" action="/calendars/ics" novalidate>
{csrf}
<label for="ics_url">Private ICS link</label>
<input id="ics_url" name="ics_url" type="url" inputmode="url" autocomplete="off" required
 maxlength="{MAX_URL}" placeholder="https://… or webcal://…">
<label for="link-label">Name (optional)</label>
<input id="link-label" name="label" type="text" maxlength="{MAX_LABEL}"
 value="{_e(entered_label)}" placeholder="e.g. Work">
<div class="actions"><button type="submit">Add link</button></div>
</form>
</section>
<section class="card" aria-labelledby="upload">
<div class="card-head"><h2 id="upload">Upload a calendar file</h2>
<p class="muted" id="upload-hint">An exported <code>.ics</code> file, up to
{MAX_UPLOAD // 1024} KB. Recurring events repeat in your picks; upload a new copy when it
changes.</p></div>
<form method="post" action="/calendars/upload" enctype="multipart/form-data">
{csrf}
<label for="calendar_file">Calendar file</label>
<input id="calendar_file" name="calendar_file" type="file" accept=".ics,text/calendar" required
 aria-describedby="upload-hint">
<label for="file-label">Name (optional)</label>
<input id="file-label" name="label" type="text" maxlength="{MAX_LABEL}" placeholder="e.g. Classes">
<div class="actions"><button type="submit">Upload file</button></div>
</form>
</section>
<p class="actions"><a class="btn secondary" href="/today">Today's outfit</a>
<a class="btn secondary" href="/settings">Settings</a></p>
"""
        return self.pages.render(request, "Calendars", body, token=token, status_code=status_code)

    async def index(self, request: Request) -> Response:
        user = self._user(request)
        if user is None or self._other_user(request):
            return forbidden()
        await run_in_threadpool(user.learn_accounts)
        sources = await run_in_threadpool(user.sources)
        return self._render(request, sources)

    async def _fail(
        self, request: Request, user: UserCalendars, message: str, status: int, label: str = ""
    ) -> Response:
        sources = await run_in_threadpool(user.sources)
        return self._render(
            request, sources, error=message, entered_label=label, status_code=status
        )

    # ---- ICS links and files -------------------------------------------------------------------

    async def add_link(self, request: Request) -> Response:
        user = self._user(request)
        if user is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            raw_url = str(form.get("ics_url") or "")
            label = str(form.get("label") or "")
        finally:
            await form.close()
        try:
            with self.pages.redactor.protect(raw_url.strip()):
                source = await run_in_threadpool(user.add_link, raw_url, label)
        except CalendarInputError as e:
            return await self._fail(request, user, str(e), 422, label)
        return self._redirect(
            "/calendars?notice=added_warn"
            if source.status == "error"
            else "/calendars?notice=added"
        )

    async def upload(self, request: Request) -> Response:
        user = self._user(request)
        if user is None:
            return forbidden()
        form = await request.form(max_files=1, max_fields=10)
        try:
            if self._other_user(request, form):
                return forbidden()
            upload = form.get("calendar_file")
            label = str(form.get("label") or "")
            name, data = "", b""
            if isinstance(upload, UploadFile):
                name = upload.filename or ""
                data = await upload.read(MAX_UPLOAD + 1)
        finally:
            await form.close()
        try:
            await run_in_threadpool(user.add_file, name, data, label)
        except CalendarInputError as e:
            return await self._fail(request, user, str(e), 422, label)
        return self._redirect("/calendars?notice=uploaded")

    async def remove(self, request: Request) -> Response:
        user = self._user(request)
        if user is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
        finally:
            await form.close()
        try:
            source = await run_in_threadpool(user.remove, request.path_params["source_id"])
        except CalendarNotFoundError:
            return not_found()
        return self._redirect(
            "/calendars?notice=disconnected" if source.is_oauth else "/calendars?notice=removed"
        )

    # ---- choosing an account's calendars -------------------------------------------------------

    def _render_choose(
        self,
        request: Request,
        source: CalendarSource,
        calendars: list[AccountCalendar],
        ticked: set[str],
        *,
        error: str = "",
        status_code: int = 200,
    ) -> Response:
        token = self.pages.tokens.issue(identity_of(request))
        boxes = []
        for n, calendar in enumerate(calendars):
            mark = " checked" if calendar.id in ticked else ""
            main = '<span class="muted">Main calendar</span>' if calendar.main else ""
            boxes.append(
                f'<label for="calendar-{n}"><input id="calendar-{n}" name="calendar" '
                f'type="checkbox" value="{_e(calendar.id)}"{mark}>'
                f"<span>{_e(calendar.name)}{main}</span></label>"
            )
        if boxes:
            form = f"""<form method="post" action="/calendars/{_e(source.id)}/choose">
{self._csrf(token)}
<div class="picker" role="group" aria-labelledby="choose">{"".join(boxes)}</div>
<div class="actions"><button type="submit">Save calendars</button></div>
</form>"""
        else:
            form = '<p class="empty">This account has no calendars that can be read.</p>'
        body = f"""<div class="page-head"><div><h1>Choose calendars</h1>
<p>{_e(source.name)}</p></div></div>
{_error_card(error) if error else ""}
<section class="card" aria-labelledby="choose">
<div class="card-head"><h2 id="choose">Calendars to read</h2>
<p class="muted">Tick the calendars whose events should change what you wear, up to
{MAX_CHOSEN}. Leave out ones like birthdays or holidays.</p></div>
{form}
</section>
<p class="actions"><a class="btn secondary" href="/calendars">Back to calendars</a></p>
"""
        return self.pages.render(
            request, "Choose calendars", body, token=token, status_code=status_code
        )

    async def choose(self, request: Request) -> Response:
        user = self._user(request)
        if user is None or self._other_user(request):
            return forbidden()
        source_id = request.path_params["source_id"]
        try:
            calendars = await run_in_threadpool(user.list_calendars, source_id)
            source = await run_in_threadpool(user.get, source_id)  # now named after its account
            ticked = await run_in_threadpool(user.chosen_ids, source_id)
        except CalendarNotFoundError:
            return not_found()
        except OAuthError as e:
            return await self._fail(request, user, str(e), 502)
        ticked = ticked or {c.id for c in calendars if c.main}
        return self._render_choose(request, source, calendars, ticked)

    async def save_choice(self, request: Request) -> Response:
        user = self._user(request)
        if user is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            ids = {i for i in form.getlist("calendar") if isinstance(i, str)}
        finally:
            await form.close()
        source_id = request.path_params["source_id"]
        try:
            try:
                await run_in_threadpool(user.choose_calendars, source_id, ids)
            except CalendarInputError as e:
                calendars = await run_in_threadpool(user.list_calendars, source_id)
                source = await run_in_threadpool(user.get, source_id)
                return self._render_choose(
                    request, source, calendars, ids, error=str(e), status_code=422
                )
        except CalendarNotFoundError:
            return not_found()
        except OAuthError as e:
            return await self._fail(request, user, str(e), 502)
        return self._redirect("/calendars?notice=chosen")

    # ---- OAuth ---------------------------------------------------------------------------------

    async def connect(self, request: Request) -> Response:
        user = self._user(request)
        if user is None:
            return forbidden()
        provider = request.path_params["provider"]
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
        finally:
            await form.close()
        if provider not in PROVIDERS:
            return not_found()
        try:
            url = await run_in_threadpool(
                user.start_oauth, provider, self.redirect_uri(request, provider)
            )
        except CalendarInputError as e:
            return await self._fail(request, user, str(e), 422)
        except OAuthError as e:
            return await self._fail(request, user, str(e), 400)
        return self._redirect(url)

    async def callback(self, request: Request) -> Response:
        user = self._user(request)
        if user is None or self._other_user(request):
            return forbidden()
        provider = request.path_params["provider"]
        if provider not in PROVIDERS:
            return not_found()
        params = request.query_params
        state = params.get("state", "")
        code = params.get("code", "")
        error = params.get("error", "")
        try:
            source = await run_in_threadpool(user.finish_oauth, provider, state, code, error)
        except OAuthStateError as e:
            log.info("Calendar callback refused (%s): %s", provider, e)
            return await self._fail(
                request,
                user,
                "This calendar sign-in wasn't started by you here, was already used or has "
                "expired, so nothing was connected. Start again with the Connect button.",
                400,
            )
        except CalendarInputError as e:
            return await self._fail(request, user, str(e), 422)
        except OAuthError as e:
            return await self._fail(request, user, str(e), 502)
        if source is None:
            return self._redirect("/calendars?notice=cancelled")
        return self._redirect("/calendars?notice=connected")

    def routes(self) -> list[Route]:
        return [
            Route("/calendars", self.index, methods=["GET"]),
            Route("/calendars/ics", self.add_link, methods=["POST"]),
            Route("/calendars/upload", self.upload, methods=["POST"]),
            Route("/calendars/{source_id}/remove", self.remove, methods=["POST"]),
            Route("/calendars/{source_id}/choose", self.choose, methods=["GET"]),
            Route("/calendars/{source_id}/choose", self.save_choice, methods=["POST"]),
            Route("/connect/{provider}", self.connect, methods=["POST"]),
            Route("/oauth/{provider}/callback", self.callback, methods=["GET"]),
        ]

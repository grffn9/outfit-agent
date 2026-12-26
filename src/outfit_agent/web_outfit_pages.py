"""Outfit pages for `outfit web`: the day's outfit (with the morning auto-pick, on-demand picks
and re-picks), picks from only the items you have with you, confirming worn items or logging
what was actually worn, skipping a day, and the outfit history.

Every route runs behind the same Access and CSRF guards as the rest of the app (see `web.py`)
and reads only the signed-in user's own outfits (`web_outfits.UserOutfits`). Outfits are
addressed by random refs, so another user's outfit URL is a 404 here, and a request naming
another user is a 403. Pages are plain HTML forms that work without JavaScript.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from .csrf import FIELD as CSRF_FIELD
from .items import Item
from .theme import day_text, facts, item_tiles, tag, thumbs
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
from .web_ai import source_text
from .web_outfits import (
    LOG_BACK,
    MAX_OCCASION,
    PICK_AHEAD,
    OutfitEntry,
    OutfitError,
    OutfitNotFoundError,
    Outfits,
    Pick,
    UserOutfits,
    parse_day,
)
from .web_store import UserContext, small_number

STATUS_TEXT = {"planned": "Picked", "worn": "Worn", "skipped": "Skipped"}
STATUS_CLASS = {"planned": "status-planned", "worn": "status-available", "skipped": "status-away"}
NOTICES = {
    "picked": "Outfit picked.",
    "repicked": "Picked again.",
    "worn": "Logged as worn.",
    "skipped": "Skipped: this day won't count as worn.",
    "planned": "Back to picked: not logged as worn or skipped.",
    "logged": "Logged what you wore.",
    "with": "Saved as the day's outfit.",
}
NEXT_PAGES = ("today", "history", "outfit")


def _notice(request: Request) -> str:
    text = NOTICES.get(request.query_params.get("notice", ""))
    return f'<p class="card ok" role="status">{_e(text)}</p>' if text else ""


def _error_card(message: str, title: str = "Not done") -> str:
    return (
        '<section class="card err" role="alert" aria-labelledby="outfit-error">'
        f'<h2 id="outfit-error">{_e(title)}</h2><p>{_e(message)}</p></section>'
    )


def _status_badge(status: str) -> str:
    return (
        f'<span class="badge {STATUS_CLASS.get(status, "")}">'
        f"{_e(STATUS_TEXT.get(status, status))}</span>"
    )


def _item_label(item_id: str, items: Mapping[str, Item]) -> str:
    item = items.get(item_id)
    return f"{item.name} ({item_id})" if item else item_id


def _item_rows(ids: Sequence[str], items: Mapping[str, Item]) -> str:
    rows = []
    for item_id in ids:
        item = items.get(item_id)
        if item is None:
            rows.append(
                f'<li class="item-row">{tag(None)}<div>{_e(item_id)} (no longer in closet)'
                "</div></li>"
            )
            continue
        rows.append(
            f'<li class="item-row">{tag(item)}<div><strong>{_e(item.name)}</strong><br>'
            f'<span class="muted">{_e(facts(item))}</span></div> '
            f'<span class="code">{_e(item.id)}</span></li>'
        )
    return f'<ul class="item-list">{"".join(rows)}</ul>'


def _source_text(source: str) -> str:
    if source == "rules":
        return "Picked by the offline rules"
    if source:
        return f"Picked by {source_text(source)}"
    return ""


class OutfitPages:
    def __init__(self, pages: Pages, outfits: Outfits):
        self.pages = pages
        self.outfits = outfits

    # ---- helpers -----------------------------------------------------------------------------

    def _user(self, request: Request) -> UserOutfits | None:
        identity = identity_of(request)
        if not identity.is_user:
            return None
        return self.outfits.for_user(identity)

    def _token(self, request: Request) -> str:
        return self.pages.tokens.issue(identity_of(request))

    def _csrf(self, token: str) -> str:
        return f'<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">'

    def _other_user(self, request: Request, *sources: Mapping[str, object]) -> bool:
        return _targets_other_user(identity_of(request), request.query_params, *sources)

    @staticmethod
    def _redirect(url: str) -> Response:
        return RedirectResponse(url, status_code=303, headers=SECURITY_HEADERS)

    @staticmethod
    def _day_url(day: date, notice: str = "") -> str:
        extra = f"&notice={notice}" if notice else ""
        return f"/today?date={day.isoformat()}{extra}"

    def _status_form(
        self, token: str, entry: OutfitEntry, status: str, label: str, nxt: str, css: str = ""
    ) -> str:
        cls = f' class="{css}"' if css else ""
        action = {"worn": "wore", "skipped": "skip", "planned": "unlog"}[status]
        return (
            f'<form method="post" action="/outfits/{_e(entry.ref)}/{action}">'
            f'{self._csrf(token)}<input type="hidden" name="next" value="{_e(nxt)}">'
            f'<button type="submit"{cls}>{_e(label)}</button></form>'
        )

    def _pick_form(
        self, token: str, day: date, label: str, *, repick: bool = False, occasion: str = ""
    ) -> str:
        """A pick button. A re-pick reuses the saved occasion unless the form sends another, so
        when there is one it is shown, filled in, to keep, change or clear."""
        again = '<input type="hidden" name="again" value="1">' if repick else ""
        css = ' class="secondary"' if repick else ""
        field = (
            f'<label for="repick-occasion-{day.isoformat()}">Occasion for the re-pick</label>'
            f'<input id="repick-occasion-{day.isoformat()}" name="occasion" type="text" '
            f'maxlength="{MAX_OCCASION}" value="{_e(occasion)}">'
            if repick and occasion
            else ""
        )
        return (
            f'<form method="post" action="/today/pick">{self._csrf(token)}'
            f'<input type="hidden" name="date" value="{day.isoformat()}">{again}{field}'
            f'<button type="submit"{css}>{_e(label)}</button></form>'
        )

    def _skip_day_form(self, token: str, day: date) -> str:
        return (
            f'<form method="post" action="/today/skip">{self._csrf(token)}'
            f'<input type="hidden" name="date" value="{day.isoformat()}">'
            '<button type="submit" class="danger">Skip this day</button></form>'
        )

    @staticmethod
    def _picker(prefix: str, items: Sequence[Item], selected: Sequence[str] = ()) -> str:
        """Items as checkboxes, plus a box to type names or IDs. Both add up to one choice."""
        chosen = set(selected)
        boxes = []
        for it in items:
            mark = " checked" if it.id in chosen else ""
            boxes.append(
                f'<label for="{prefix}-{_e(it.id)}"><input id="{prefix}-{_e(it.id)}" name="item" '
                f'type="checkbox" value="{_e(it.id)}"{mark}>{tag(it)}<span>{_e(it.name)}'
                f'<span class="muted">{_e(it.id)}</span></span></label>'
            )
        return f'<div class="picker">{"".join(boxes)}</div>'

    @staticmethod
    def _chosen(form: FormData) -> tuple[list[str], str]:
        """The ticked item IDs and the typed names of a submitted picker."""
        ids = [i for key in ("item", "items") for i in form.getlist(key) if isinstance(i, str)]
        names = ", ".join(n for n in form.getlist("names") if isinstance(n, str))
        return ids, names[:600]

    def _outfit_card(
        self,
        token: str,
        entry: OutfitEntry,
        items: Mapping[str, Item],
        *,
        nxt: str,
        today: date,
        heading_id: str = "pick",
        show_repick: bool = True,
    ) -> str:
        outfit = entry.outfit
        status = outfit.status
        parts = [
            f'<section class="card look" aria-labelledby="{heading_id}">',
            f'<div class="look-head"><p>{_status_badge(status)}</p>',
            f'<h2 id="{heading_id}">{_e(outfit.summary or "Your outfit")}</h2>',
        ]
        if entry.weather:
            parts.append(f'<p class="weather"><strong>Weather:</strong> {_e(entry.weather)}</p>')
        if entry.occasion:
            parts.append(f"<p><strong>Occasion:</strong> {_e(entry.occasion)}</p>")
        if entry.events:  # calendar text is someone else's: shown escaped, never as markup
            lines = "".join(f"<li>{_e(line)}</li>" for line in entry.events)
            parts.append(
                f'<h3>On your calendar</h3><ul class="events" aria-label="Events this outfit was '
                f'picked for">{lines}</ul>'
            )
        parts.append('</div><div class="look-items">')
        if outfit.items:
            parts.append(item_tiles(outfit.items, items))
        else:
            parts.append('<p class="muted">No items.</p>')
        if outfit.bring:
            parts.append("<h3>Bring along</h3>" + _item_rows(outfit.bring, items))
        parts.append("</div>")
        notes = []
        if outfit.why:
            notes.append(f"<h3>Why</h3><p>{_e(outfit.why)}</p>")
        if outfit.tips:
            tips = "".join(f"<li>{_e(t)}</li>" for t in outfit.tips)
            notes.append(f"<h3>Tips</h3><ul>{tips}</ul>")
        if entry.note:
            notes.append(f'<p class="card note" role="note">{_e(entry.note)}</p>')
        source = " · ".join(t for t in (entry.origin_label, _source_text(outfit.source)) if t)
        notes.append(f'<p class="source">{_e(source)}</p>')

        # Order matters to people scanning the buttons: change it, confirm it, or skip it.
        actions = []
        if show_repick and status != "worn" and today <= entry.day:
            label = "Re-pick" if outfit.items else "Pick an outfit"
            actions.append(
                self._pick_form(token, entry.day, label, repick=True, occasion=entry.occasion)
            )
        if status != "worn" and outfit.items and entry.day <= today:  # not before it happens
            actions.append(self._status_form(token, entry, "worn", "Wore this", nxt))
        if status == "worn" and entry.origin != "manual" and outfit.kind != "manual":
            # A confirmed pick can go back to picked; a hand-logged outfit is changed by logging.
            actions.append(
                self._status_form(token, entry, "planned", "Undo worn", nxt, "secondary")
            )
        if status != "skipped":
            actions.append(
                self._status_form(token, entry, "skipped", "Skip this day", nxt, "danger")
            )
        elif outfit.items:  # an empty skipped day is undone by picking or logging instead
            actions.append(
                self._status_form(token, entry, "planned", "Undo skip", nxt, "secondary")
            )
        parts.append(f'<div class="actions">{"".join(actions)}</div>')
        parts.append(f'<div class="look-notes">{"".join(notes)}</div>')
        parts.append("</section>")
        return "".join(parts)

    def _worn_form(
        self,
        token: str,
        day: date,
        items: Sequence[Item],
        selected: Sequence[str] = (),
        names: str = "",
    ) -> str:
        return f"""<form method="post" action="/today/worn">
{self._csrf(token)}
<input type="hidden" name="date" value="{day.isoformat()}">
<p class="legend" id="worn-label">Items you wore</p>
<div role="group" aria-labelledby="worn-label">{self._picker("worn", items, selected)}</div>
<label for="worn-items">Or type item names or IDs</label>
<input id="worn-items" name="names" type="text" maxlength="600"
 placeholder="e.g. oxford, chinos, SHO-001" value="{_e(names)}">
<div class="actions"><button type="submit">Log what I actually wore</button></div>
</form>"""

    def _override(self, token: str, day: date, items: Sequence[Item]) -> str:
        return f"""<details class="card">
<summary><h2>Wore something else?</h2>
<span class="muted">Log what you had on instead, so the next picks know.</span></summary>
<div class="fold">{self._worn_form(token, day, items)}</div>
</details>"""

    def _day_form(self, token: str, day: date, today: date) -> str:
        last = today + timedelta(days=PICK_AHEAD)
        value = day if today <= day <= last else today
        return f"""<details class="card">
<summary><h2>Pick for another day or occasion</h2>
<span class="muted">Up to {PICK_AHEAD} days ahead, around anything special you have on.</span>
</summary>
<div class="fold"><form method="post" action="/today/pick">
{self._csrf(token)}
<div class="fields">
<div class="field">
<label for="pick-date">Day</label>
<input id="pick-date" name="date" type="date" value="{value.isoformat()}"
 min="{today.isoformat()}" max="{last.isoformat()}" required>
</div>
<div class="field">
<label for="pick-occasion">Anything special? (optional)</label>
<input id="pick-occasion" name="occasion" type="text" maxlength="{MAX_OCCASION}"
 placeholder="e.g. dinner with friends">
</div>
</div>
<div class="actions"><button type="submit">Pick outfit</button></div>
</form></div>
</details>"""

    def _day_nav(self, day: date, today: date) -> str:
        next_label = "Tomorrow" if day == today else "Next day"
        links = []
        if day > date.min:
            links.append(f'<a href="{self._day_url(day - timedelta(days=1))}">Previous day</a>')
        if day != today:
            links.append('<a href="/today">Today</a>')
        if day < date.max:
            links.append(f'<a href="{self._day_url(day + timedelta(days=1))}">{next_label}</a>')
        return f'<nav class="day-nav" aria-label="Other days">{"".join(links)}</nav>'

    @staticmethod
    def _waiting_text(
        context: UserContext, day: date, today: date, closet_empty: bool, for_profile: bool
    ) -> str:
        if closet_empty:
            return (
                '<p>Nothing in your closet is available to wear yet. <a href="/closet/add">'
                "Add items</a> to get outfit picks.</p>"
            )
        if day != today:
            return "<p>No outfit picked for this day yet.</p>"
        if not context.preferences.updated:
            return (
                "<p>No outfit picked yet today. Save your timezone and morning time in "
                '<a href="/settings">Settings</a> to have one ready every morning.</p>'
            )
        morning = context.format_time(context.morning)
        if context.now().time().replace(tzinfo=None) < context.morning.replace(tzinfo=None):
            return (
                f"<p>Your morning pick will be ready at {_e(morning)} "
                f"({_e(context.timezone)}). You can pick one now instead.</p>"
            )
        if for_profile:
            return (
                "<p>Your AI profile can't be reached right now, so your morning pick is waiting "
                "for it. You can pick one now instead.</p>"
            )
        return "<p>No outfit picked yet today.</p>"

    # ---- the day's outfit ----------------------------------------------------------------------

    async def today(self, request: Request) -> Response:
        user = self._user(request)
        if user is None or self._other_user(request):
            return forbidden()
        context = await self.pages.user_context(request)
        today = context.today()
        error = ""
        try:
            day = parse_day(request.query_params.get("date"), today)
        except OutfitError as e:
            day, error = today, e.message
        if day == today:
            try:
                await run_in_threadpool(user.ensure_morning)
            except Exception as e:  # the page still shows; the scheduler tries again
                log.warning("Morning pick on page view failed: %s", type(e).__name__)
        return await self._render_today(request, user, context, day, error=error)

    async def _render_today(
        self,
        request: Request,
        user: UserOutfits,
        context: UserContext,
        day: date,
        *,
        error: str = "",
        status_code: int = 200,
    ) -> Response:
        today = context.today()
        entry = await run_in_threadpool(user.for_day, day)
        items = await run_in_threadpool(user.items_by_id)
        token = self._token(request)
        heading = "Today's outfit" if day == today else f"Outfit for {day:%A, %B} {day.day}"
        parts = [
            f'<div class="page-head"><div><h1>{_e(heading)}</h1><p>{day_text(day)}</p></div>'
            f"{self._day_nav(day, today)}</div>",
            _notice(request),
            _error_card(error) if error else "",
        ]
        wearable = [it for it in items.values() if it.status != "retired"]
        if entry is not None:
            parts.append(self._outfit_card(token, entry, items, nxt="today", today=today))
            if day <= today:  # starts empty, so only what the user chooses gets logged
                parts.append(self._override(token, day, wearable))
        else:
            available = any(it.status == "available" for it in items.values())
            label = "Pick today's outfit" if day == today else f"Pick an outfit for {day:%A}"
            can_pick = available and today <= day <= today + timedelta(days=PICK_AHEAD)
            log_link = (
                f'<a class="btn secondary" href="/today/worn?date={day.isoformat()}">'
                "Log what you wore</a>"
                if day <= today and wearable
                else ""
            )
            pick_form = self._pick_form(token, day, label) if can_pick else ""
            can_skip = today - timedelta(days=LOG_BACK) <= day <= today + timedelta(days=PICK_AHEAD)
            skip_form = self._skip_day_form(token, day) if can_skip else ""
            for_profile = await run_in_threadpool(user.waiting_for_profile, day)
            parts.append(
                '<section class="card" aria-labelledby="pick">'
                '<h2 id="pick">No outfit yet</h2>'
                f"{self._waiting_text(context, day, today, not available, for_profile)}"
                f'<div class="actions">{pick_form}{log_link}{skip_form}</div></section>'
            )
        if any(it.status == "available" for it in items.values()):
            parts.append(self._day_form(token, day, today))
        if wearable:
            parts.append(
                '<p class="actions"><a class="btn secondary" href="/with">Pick from items with '
                'you</a><a class="btn secondary" href="/history">Outfit history</a></p>'
            )
        return self.pages.render(
            request, heading, "\n".join(p for p in parts if p), token=token, status_code=status_code
        )

    async def pick(self, request: Request) -> Response:
        user = self._user(request)
        if user is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            dates = [d for d in form.getlist("date") if isinstance(d, str) and d.strip()]
            raw_date = dates[-1] if dates else ""
            again = form.get("again") == "1"
            raw_occasion = form.get("occasion")  # absent: a re-pick keeps the saved occasion
            occasion = None if raw_occasion is None else str(raw_occasion)
        finally:
            await form.close()
        context = await self.pages.user_context(request)
        day = context.today()
        try:
            day = parse_day(raw_date, day)
            await run_in_threadpool(
                lambda: user.pick(
                    day, origin="repick" if again else "pick", occasion=occasion, repick=again
                )
            )
        except OutfitError as e:
            return await self._render_today(
                request, user, context, day, error=e.message, status_code=e.status
            )
        return self._redirect(self._day_url(day, "repicked" if again else "picked"))

    # ---- worn, skipped, logged -------------------------------------------------------------------

    async def _set_status(self, request: Request, status: str) -> Response:
        user = self._user(request)
        if user is None:
            return forbidden()
        ref = request.path_params["ref"]
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            nxt = str(form.get("next") or "today")
        finally:
            await form.close()
        try:
            entry = await run_in_threadpool(user.set_status, ref, status)
        except OutfitNotFoundError:
            return not_found()
        except OutfitError as e:
            context = await self.pages.user_context(request)
            return await self._render_today(
                request, user, context, context.today(), error=e.message, status_code=e.status
            )
        if nxt == "history":
            return self._redirect(f"/history?notice={entry.status}")
        if nxt == "outfit":
            return self._redirect(f"/outfits/{entry.ref}?notice={entry.status}")
        return self._redirect(self._day_url(entry.day, entry.status))

    async def skip_day(self, request: Request) -> Response:
        """Skip a day by date, whether or not it has an outfit yet."""
        user = self._user(request)
        if user is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            raw_date = str(form.get("date") or "")
        finally:
            await form.close()
        context = await self.pages.user_context(request)
        day = context.today()
        try:
            day = parse_day(raw_date, day)
            entry = await run_in_threadpool(user.skip_day, day)
        except OutfitError as e:
            return await self._render_today(
                request, user, context, day, error=e.message, status_code=e.status
            )
        return self._redirect(self._day_url(entry.day, "skipped"))

    async def wore(self, request: Request) -> Response:
        return await self._set_status(request, "worn")

    async def skip(self, request: Request) -> Response:
        return await self._set_status(request, "skipped")

    async def unlog(self, request: Request) -> Response:
        return await self._set_status(request, "planned")

    async def log_page(self, request: Request) -> Response:
        user = self._user(request)
        if user is None or self._other_user(request):
            return forbidden()
        context = await self.pages.user_context(request)
        try:
            day = parse_day(request.query_params.get("date"), context.today())
        except OutfitError:
            day = context.today()
        return await self._render_log(request, user, day)

    async def _render_log(
        self,
        request: Request,
        user: UserOutfits,
        day: date,
        *,
        error: str = "",
        selected: Sequence[str] = (),
        names: str = "",
        status_code: int = 200,
    ) -> Response:
        token = self._token(request)
        wearable = await run_in_threadpool(user.wearable)
        if wearable:
            form = (
                '<section class="card" aria-labelledby="log"><div class="card-head">'
                '<h2 id="log">What did you wear?</h2><p class="muted">It replaces this day\'s '
                "outfit in your history, so the next picks know what you wore.</p></div>"
                f"{self._worn_form(token, day, wearable, selected, names)}</section>"
            )
        else:
            form = (
                '<p class="empty">Your closet is empty. <a href="/closet/add">Add items</a> '
                "first.</p>"
            )
        body = (
            f'<a class="crumb" href="{self._day_url(day)}">Back to the day</a>'
            f'<div class="page-head"><div><h1>Log what you wore</h1><p>{day_text(day)}</p></div>'
            "</div>"
            f"{_error_card(error, 'Not logged') if error else ''}{form}"
        )
        return self.pages.render(
            request, "Log what you wore", body, token=token, status_code=status_code
        )

    async def log_worn(self, request: Request) -> Response:
        user = self._user(request)
        if user is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            raw_date = str(form.get("date") or "")
            ids, names = self._chosen(form)
        finally:
            await form.close()
        context = await self.pages.user_context(request)
        try:
            day = parse_day(raw_date, context.today())
        except OutfitError as e:
            return await self._render_log(
                request,
                user,
                context.today(),
                error=e.message,
                selected=ids,
                names=names,
                status_code=e.status,
            )
        try:
            await run_in_threadpool(user.log_worn, day, ids, names)
        except OutfitError as e:
            return await self._render_log(
                request,
                user,
                day,
                error=e.message,
                selected=ids,
                names=names,
                status_code=e.status,
            )
        return self._redirect(self._day_url(day, "logged"))

    # ---- items with you ------------------------------------------------------------------------

    async def with_page(self, request: Request) -> Response:
        user = self._user(request)
        if user is None or self._other_user(request):
            return forbidden()
        context = await self.pages.user_context(request)
        return await self._render_with(request, user, context)

    async def _render_with(
        self,
        request: Request,
        user: UserOutfits,
        context: UserContext,
        *,
        error: str = "",
        values: Mapping[str, object] | None = None,
        status_code: int = 200,
    ) -> Response:
        token = self._token(request)
        values = values or {}
        wearable = await run_in_threadpool(user.wearable)
        today = context.today()
        last = today + timedelta(days=PICK_AHEAD)
        day = str(values.get("date") or today.isoformat())
        selected = values.get("items") or []
        if wearable:
            form = f"""<form method="post" action="/with">
{self._csrf(token)}
<p class="legend" id="with-label">Items you have with you</p>
<div role="group" aria-labelledby="with-label">
{self._picker("with", wearable, selected if isinstance(selected, list) else [])}</div>
<label for="with-items">Or type item names or IDs</label>
<input id="with-items" name="names" type="text" maxlength="600"
 placeholder="e.g. oxford, chinos, SHO-001" value="{_e(str(values.get("names") or ""))}">
<div class="fields">
<div class="field">
<label for="with-occasion">Occasion (optional)</label>
<input id="with-occasion" name="occasion" type="text" maxlength="{MAX_OCCASION}"
 value="{_e(str(values.get("occasion") or ""))}" placeholder="e.g. casual coffee">
</div>
<div class="field">
<label for="with-date">Day</label>
<input id="with-date" name="date" type="date" value="{_e(day)}" min="{today.isoformat()}"
 max="{last.isoformat()}" required>
</div>
</div>
<label class="check" for="with-wear"><input id="with-wear" name="wear" type="checkbox"
 value="yes"> Make it that day's outfit</label>
<div class="actions"><button type="submit">Pick an outfit from these</button></div>
</form>"""
        else:
            form = '<p>Your closet is empty. <a href="/closet/add">Add items</a> first.</p>'
        body = f"""<a class="crumb" href="/today">Back to today's outfit</a>
<h1>Pick from items with you</h1>
{_error_card(error) if error else ""}
<section class="card" aria-labelledby="subset">
<div class="card-head"><h2 id="subset">What do you have?</h2>
<p class="muted">Away from home, or packing light? The pick uses only these items, plus the
weather and your preferences.</p></div>
{form}
</section>
"""
        return self.pages.render(
            request, "Pick from items with you", body, token=token, status_code=status_code
        )

    async def with_pick(self, request: Request) -> Response:
        user = self._user(request)
        if user is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            ids, names = self._chosen(form)
            values: dict[str, object] = {
                "items": ids,
                "names": names,
                "occasion": str(form.get("occasion") or ""),
                "date": str(form.get("date") or ""),
            }
            wear = isinstance(form.get("wear"), str)
        finally:
            await form.close()
        context = await self.pages.user_context(request)
        try:
            day = parse_day(str(values["date"]), context.today())
            pick = await run_in_threadpool(
                lambda: user.pick_with(
                    day,
                    values["items"],  # type: ignore[arg-type]
                    str(values["names"]),
                    str(values["occasion"]),
                    wear=wear,
                )
            )
        except OutfitError as e:
            return await self._render_with(
                request, user, context, error=e.message, values=values, status_code=e.status
            )
        if pick.entry is not None:
            return self._redirect(self._day_url(pick.day, "with"))
        items = await run_in_threadpool(user.items_by_id)
        return self._render_with_result(request, pick, items)

    def _render_with_result(
        self, request: Request, pick: Pick, items: Mapping[str, Item]
    ) -> Response:
        sug = pick.suggestion
        parts = [
            '<a class="crumb" href="/with">Choose different items</a><div class="page-head"><div>'
            f"<h1>Your outfit from these items</h1><p>{day_text(pick.day)}</p></div></div>",
            '<section class="card look" aria-labelledby="with-pick">',
            f'<div class="look-head"><h2 id="with-pick">{_e(sug.summary or "Your outfit")}</h2>',
        ]
        if pick.weather:
            parts.append(f'<p class="weather"><strong>Weather:</strong> {_e(pick.weather)}</p>')
        parts.append('</div><div class="look-items">')
        if sug.items:
            parts.append(item_tiles(sug.items, items))
        else:
            parts.append("<p>None of those items is needed in this weather.</p>")
        if sug.bring:
            parts.append("<h3>Bring along</h3>" + _item_rows(sug.bring, items))
        parts.append('</div><div class="look-notes">')
        if sug.why:
            parts.append(f"<h3>Why</h3><p>{_e(sug.why)}</p>")
        if sug.tips:
            parts.append("<h3>Tips</h3><ul>" + "".join(f"<li>{_e(t)}</li>" for t in sug.tips))
            parts.append("</ul>")
        for note in pick.notes:
            parts.append(f'<p class="card note" role="note">{_e(note)}</p>')
        source = _source_text(sug.source)
        if source:
            parts.append(f'<p class="source">{_e(source)}</p>')
        parts.append(
            '<p class="muted">Not saved. To make it the day\'s outfit, pick again with "Make it '
            "that day's outfit\" ticked.</p></div></section>"
            '<p class="actions"><a class="btn secondary" href="/today">Back to today\'s outfit</a>'
            "</p>"
        )
        return self.pages.render(request, "Your outfit from these items", "".join(parts))

    # ---- history ---------------------------------------------------------------------------------

    async def history(self, request: Request) -> Response:
        user = self._user(request)
        if user is None or self._other_user(request):
            return forbidden()
        number = small_number(request.query_params.get("page", "")) or 1
        result = await run_in_threadpool(user.history_page, number)
        entries = result.entries
        items = await run_in_threadpool(user.items_by_id)
        counts = result.totals
        if entries:
            rows = []
            for entry in entries:
                names = ", ".join(_item_label(i, items) for i in entry.outfit.items) or "No items"
                pictures = thumbs(entry.outfit.items, items)
                offline = " · offline rules" if entry.offline else ""
                rows.append(
                    '<li class="log-row"><div>'
                    f'<a href="/outfits/{_e(entry.ref)}">{day_text(entry.day, short=True)}</a><br>'
                    f"{_status_badge(entry.status)}</div><div>{pictures}<p>{_e(names)}</p>"
                    f'<span class="muted">{_e(entry.origin_label)}{offline}</span></div></li>'
                )
            listing = f'<ul class="item-list">{"".join(rows)}</ul>'
        else:
            listing = (
                '<p class="empty">No outfits yet. <a href="/today">Pick today\'s outfit</a> to '
                "start your history.</p>"
            )
        summary = (
            f"In all: {counts['worn']} worn, {counts['skipped']} skipped, {counts['planned']} "
            "picked and not logged yet."
        )
        pager = ""
        if result.pages > 1:
            links = []
            if result.page > 1:
                links.append(f'<a href="/history?page={result.page - 1}" rel="prev">Newer</a>')
            links.append(f"<span>Page {result.page} of {result.pages}</span>")
            if result.page < result.pages:
                links.append(f'<a href="/history?page={result.page + 1}" rel="next">Older</a>')
            pager = f'<nav class="filters" aria-label="History pages">{" ".join(links)}</nav>'
        body = f"""<div class="page-head"><div><h1>Outfit history</h1><p>{_e(summary)}</p></div>
<p class="actions"><a class="btn" href="/today/worn">Log what you wore</a></p></div>
{_notice(request)}
<section class="card" aria-labelledby="days">
<div class="card-head"><h2 id="days">Your days</h2>
<p class="muted">Picked outfits count as worn for variety unless you skip them.</p></div>
<div>
{listing}
{pager}
</div>
</section>
"""
        return self.pages.render(request, "Outfit history", body)

    async def outfit(self, request: Request) -> Response:
        user = self._user(request)
        if user is None or self._other_user(request):
            return forbidden()
        try:
            entry = await run_in_threadpool(user.entry, request.path_params["ref"])
        except OutfitNotFoundError:
            return not_found()
        items = await run_in_threadpool(user.items_by_id)
        token = self._token(request)
        context = await self.pages.user_context(request)
        card = self._outfit_card(
            token, entry, items, nxt="outfit", today=context.today(), show_repick=False
        )
        body = (
            '<a class="crumb" href="/history">Back to history</a>'
            f'<div class="page-head"><div><h1>Outfit for {day_text(entry.day)}</h1></div>'
            f'<p class="actions"><a class="btn secondary" href="{self._day_url(entry.day)}">'
            f"Open this day</a></p></div>{_notice(request)}{card}"
        )
        return self.pages.render(request, f"Outfit for {entry.day}", body, token=token)

    def routes(self) -> list[Route]:
        return [
            Route("/today", self.today, methods=["GET"]),
            Route("/today/pick", self.pick, methods=["POST"]),
            Route("/today/worn", self.log_page, methods=["GET"]),
            Route("/today/worn", self.log_worn, methods=["POST"]),
            Route("/today/skip", self.skip_day, methods=["POST"]),
            Route("/with", self.with_page, methods=["GET"]),
            Route("/with", self.with_pick, methods=["POST"]),
            Route("/history", self.history, methods=["GET"]),
            Route("/outfits/{ref}", self.outfit, methods=["GET"]),
            Route("/outfits/{ref}/wore", self.wore, methods=["POST"]),
            Route("/outfits/{ref}/skip", self.skip, methods=["POST"]),
            Route("/outfits/{ref}/unlog", self.unlog, methods=["POST"]),
        ]

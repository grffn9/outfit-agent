"""Shopping pages for `outfit web`: start an in-person session (budget and stores) and see its
closet-gap plan, judge finds by text or photo against what's left of the budget, record what
was bought, and ask for online picks with checked product links.

Every route runs behind the same Access and CSRF guards as the rest of the app (see `web.py`)
and reads only the signed-in user's own sessions (`web_shop.UserShopping`). Sessions and find
photos are addressed by random refs and names, so another user's URL is a 404 here, and a
request naming another user is a 403. Pages are plain HTML forms that work without JavaScript.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import FileResponse, RedirectResponse, Response
from starlette.routing import Route

from .csrf import FIELD as CSRF_FIELD
from .items import Item
from .render import LINK_NOTES
from .shop import Pick, Verdict
from .web import (
    SECURITY_HEADERS,
    Pages,
    _e,
    _targets_other_user,
    forbidden,
    identity_of,
    not_found,
)
from .web_ai import source_text
from .web_closet import (
    MAX_PHOTO_BYTES,
    PHOTO_TYPES,
    UploadError,
    check_upload,
)
from .web_shop import (
    MAX_FIND,
    MAX_STORES_TEXT,
    MAX_STYLE,
    MAX_WANTS,
    Find,
    Session,
    ShopInputError,
    ShopNotFoundError,
    Shopping,
    UserShopping,
    safe_link,
    wear_with,
)

VERDICT_CLASS = {"buy": "status-available", "maybe": "status-laundry", "skip": "badge-refused"}
NOTICES = {
    "bought": "Recorded as bought.",
    "unbought": "No longer counted as bought.",
    "deleted": "Shopping session deleted.",
}
MODE_TEXT = {"in-person": "in person", "online": "online"}


def _notice(request: Request) -> str:
    text = NOTICES.get(request.query_params.get("notice", ""))
    return f'<p class="card ok" role="status">{_e(text)}</p>' if text else ""


def _error_card(message: str, title: str = "Not done") -> str:
    return (
        '<section class="card err" role="alert" aria-labelledby="shop-error">'
        f'<h2 id="shop-error">{_e(title)}</h2><p>{_e(message)}</p></section>'
    )


def _label(item_id: str, items: Mapping[str, Item]) -> str:
    item = items.get(item_id)
    return f"{item.name} ({item_id})" if item else item_id


def _labels(ids: Sequence[str], items: Mapping[str, Item]) -> str:
    return ", ".join(_label(i, items) for i in ids)


def _source_text(source: str, what: str) -> str:
    if source == "rules":
        return f"{what} by the offline rules"
    if source:
        return f"{what} by {source_text(source)}"
    return ""


def _notes(notes: Sequence[str]) -> str:
    if not notes:
        return ""
    lines = "".join(f"<li>{_e(n)}</li>" for n in notes)
    return f'<div class="card note" role="note"><ul>{lines}</ul></div>'


def _session_title(session: Session) -> str:
    where = MODE_TEXT.get(session.mode, session.mode)
    return f"Shopping {where}: {session.money(session.budget)} budget"


class ShopPages:
    def __init__(self, pages: Pages, shopping: Shopping):
        self.pages = pages
        self.shopping = shopping

    # ---- helpers ---------------------------------------------------------------------------

    def _user(self, request: Request) -> UserShopping | None:
        identity = identity_of(request)
        if not identity.is_user:
            return None
        return self.shopping.for_user(identity)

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
    def _field_error(error: ShopInputError | None, name: str) -> tuple[str, str]:
        """(aria attributes, message paragraph) for a control the error is about."""
        if error is None or error.field != name:
            return "", ""
        return (
            f' aria-invalid="true" aria-describedby="{name}-error"',
            f'<p class="field-error" id="{name}-error">{_e(error.message)}</p>',
        )

    # ---- forms -----------------------------------------------------------------------------

    def _in_person_form(
        self, token: str, values: Mapping[str, str], error: ShopInputError | None
    ) -> str:
        budget_attr, budget_err = self._field_error(error, "budget")
        stores_attr, stores_err = self._field_error(error, "stores")
        wants_attr, wants_err = self._field_error(error, "wants")
        style_attr, style_err = self._field_error(error, "style")
        return f"""<section class="card" aria-labelledby="in-person">
<div class="card-head"><h2 id="in-person">Shop in person</h2>
<p class="muted">Name the stores you're going to and your budget. You get a plan for what your
closet is missing (or what you ask for) at those stores, then a verdict on each thing you find.</p>
</div>
<form method="post" action="/shop/sessions">
{self._csrf(token)}
<input type="hidden" name="mode" value="in-person">
<label for="ip-budget">Budget</label>
<input id="ip-budget" name="budget" type="text" inputmode="decimal" required maxlength="20"
 placeholder="e.g. 200" value="{_e(values.get("budget", ""))}"{budget_attr}>
{budget_err}
<label for="ip-stores">Stores</label>
<input id="ip-stores" name="stores" type="text" required maxlength="{MAX_STORES_TEXT}"
 placeholder="e.g. Uniqlo, J.Crew" value="{_e(values.get("stores", ""))}"{stores_attr}>
{stores_err}
<label for="ip-wants">Anything in particular? (optional)</label>
<input id="ip-wants" name="wants" type="text" maxlength="{MAX_WANTS}"
 placeholder="e.g. jeans, rain jacket; blank: what your closet needs"
 value="{_e(values.get("wants", ""))}"{wants_attr}>
{wants_err}
<label for="ip-style">Style you're going for (optional)</label>
<input id="ip-style" name="style" type="text" maxlength="{MAX_STYLE}"
 placeholder="e.g. smart casual" value="{_e(values.get("style", ""))}"{style_attr}>
{style_err}
<div class="actions"><button type="submit">Plan my shopping trip</button></div>
</form>
</section>"""

    def _online_form(
        self, token: str, values: Mapping[str, str], error: ShopInputError | None
    ) -> str:
        budget_attr, budget_err = self._field_error(error, "budget")
        wants_attr, wants_err = self._field_error(error, "wants")
        style_attr, style_err = self._field_error(error, "style")
        checked = " checked" if values.get("suggest", "1") else ""
        return f"""<section class="card" aria-labelledby="online">
<div class="card-head"><h2 id="online">Shop online</h2>
<p class="muted">Say what you want and your budget. You get picks from stores that sell where you
live, matched to your style and closet. Product links are checked: a dead page is swapped for the
store's own search, and a link to any other site is never shown.</p></div>
<form method="post" action="/shop/sessions">
{self._csrf(token)}
<input type="hidden" name="mode" value="online">
<label for="ol-budget">Budget</label>
<input id="ol-budget" name="budget" type="text" inputmode="decimal" required maxlength="20"
 placeholder="e.g. 160" value="{_e(values.get("budget", ""))}"{budget_attr}>
{budget_err}
<label for="ol-wants">What do you want?</label>
<input id="ol-wants" name="wants" type="text" maxlength="{MAX_WANTS}"
 placeholder="e.g. jeans, rain jacket; blank: what your closet needs"
 value="{_e(values.get("wants", ""))}"{wants_attr}>
{wants_err}
<label for="ol-style">Style you're going for (optional)</label>
<input id="ol-style" name="style" type="text" maxlength="{MAX_STYLE}"
 placeholder="e.g. smart casual" value="{_e(values.get("style", ""))}"{style_attr}>
{style_err}
<label class="check" for="ol-suggest"><input id="ol-suggest" name="suggest" type="checkbox"
 value="1"{checked}> Find specific products with links (uses your AI key's web search)</label>
<div class="actions"><button type="submit">Find picks</button></div>
</form>
</section>"""

    def _judge_form(
        self,
        token: str,
        session: Session,
        error: ShopInputError | None,
        values: Mapping[str, str],
    ) -> str:
        find_attr, find_err = self._field_error(error, "find")
        price_attr, price_err = self._field_error(error, "price")
        photo_attr, photo_err = self._field_error(error, "photo")
        return f"""<section class="card" aria-labelledby="judge">
<div class="card-head"><h2 id="judge">Found something?</h2>
<p class="muted">Describe it with its price, add a photo of it or its tag, or both. You get a
verdict that weighs your closet, your style and the {_e(session.money(session.remaining))} you
have left.</p></div>
<form method="post" action="/shop/sessions/{_e(session.ref)}/finds"
 enctype="multipart/form-data">
{self._csrf(token)}
<label for="find-text">What did you find?</label>
<input id="find-text" name="find" type="text" maxlength="{MAX_FIND}"
 placeholder="e.g. navy chore coat" value="{_e(values.get("find", ""))}"{find_attr}>
{find_err}
<label for="find-price">Price</label>
<input id="find-price" name="price" type="text" inputmode="decimal" maxlength="20"
 placeholder="e.g. 68" value="{_e(values.get("price", ""))}"{price_attr}>
{price_err}
<label for="find-photo">Photo of it or its tag (optional; JPEG, PNG or WebP)</label>
<input id="find-photo" name="photo" type="file" accept="image/jpeg,image/png,image/webp"
{photo_attr}>
{photo_err}
<div class="actions"><button type="submit">Judge this find</button></div>
</form>
</section>"""

    def _bought_form(self, token: str, session: Session, find: Find, bought: bool) -> str:
        action = "bought" if bought else "unbought"
        label = "I bought it" if bought else "Not bought after all"
        css = "" if bought else ' class="secondary"'
        return (
            f'<form method="post" action="/shop/sessions/{_e(session.ref)}/finds/'
            f'{_e(find.ref)}/{action}">{self._csrf(token)}'
            f'<button type="submit"{css}>{_e(label)}</button></form>'
        )

    # ---- pieces of the session page ---------------------------------------------------------

    @staticmethod
    def _verdict_body(session: Session, find: Find, items: Mapping[str, Item]) -> str:
        verdict: Verdict = find.verdict
        parts = [
            f'<p><span class="badge verdict {VERDICT_CLASS.get(verdict.verdict, "")}">'
            f"{_e(verdict.verdict.upper())}</span> {_e(find.text)}, "
            f"{_e(session.money(find.price))}</p>",
            f"<p>{_e(verdict.reason)}</p>",
        ]
        if verdict.pairs_with:
            parts.append(
                f"<p><strong>Goes with:</strong> {_e(_labels(verdict.pairs_with, items))}</p>"
            )
        if verdict.similar:
            parts.append(
                f"<p><strong>Similar to what you own:</strong> "
                f"{_e(_labels(verdict.similar, items))}</p>"
            )
        if find.photo:
            parts.append(
                f'<p><img class="preview" src="/shop/photos/{_e(find.photo)}" '
                f'alt="Your photo of {_e(find.text)}"></p>'
            )
        source = _source_text(verdict.source, "Judged")
        if source:
            parts.append(f'<p class="muted">{_e(source)}</p>')
        parts.append(_notes(verdict.warnings))
        return "".join(parts)

    def _verdict_card(
        self, token: str, session: Session, find: Find, items: Mapping[str, Item]
    ) -> str:
        parts = [
            '<section class="card" aria-labelledby="verdict" aria-live="polite">',
            '<h2 id="verdict">Verdict</h2>',
            self._verdict_body(session, find, items),
        ]
        if find.bought:
            parts.append(
                f"<p>Bought. {_e(session.money(session.remaining))} left of "
                f"{_e(session.money(session.budget))}.</p>"
            )
        elif find.price <= session.remaining:
            after = session.remaining - find.price
            parts.append(
                f"<p>Buying it leaves {_e(session.money(after))} of "
                f"{_e(session.money(session.budget))}.</p>"
                f'<div class="actions">{self._bought_form(token, session, find, True)}</div>'
            )
        else:
            parts.append(
                f"<p>It's over the {_e(session.money(session.remaining))} you have left.</p>"
            )
        parts.append("</section>")
        return "".join(parts)

    @staticmethod
    def _budget_card(session: Session) -> str:
        used = session.spent if session.mode == "in-person" else session.plan.total
        if session.mode == "in-person":
            line = (
                f"Spent {session.money(session.spent)} of {session.money(session.budget)}, "
                f"{session.money(session.remaining)} left."
            )
        else:
            plan = session.plan
            line = (
                f"Picks come to about {session.money(plan.total)} of "
                f"{session.money(session.budget)}, {session.money(plan.budget - plan.total)} "
                "left, before tax and shipping."
            )
        return (
            '<section class="card" aria-labelledby="budget">'
            f'<h2 id="budget">Budget</h2><p class="figure" role="status">{_e(line)}</p>'
            f'<progress class="meter" max="{session.budget:.2f}" value="{used:.2f}" '
            'aria-label="Budget used"></progress></section>'
        )

    @staticmethod
    def _pick_row(session: Session, pick: Pick, items: Mapping[str, Item]) -> str:
        parts = [
            f"<li><strong>{_e(pick.name)}</strong>, about {_e(session.money(pick.price))}"
            f' <span class="muted">({_e(pick.category)})</span>'
        ]
        if pick.why:
            parts.append(f"<br>{_e(pick.why)}")
        outfit = wear_with(pick, dict(items))
        if outfit:
            parts.append(f"<br><strong>Wear it with:</strong> {_e(_labels(outfit, items))}")
        elif pick.pairs_with:
            parts.append(f"<br><strong>Goes with:</strong> {_e(_labels(pick.pairs_with, items))}")
        url = safe_link(pick, session)
        if url:
            note = LINK_NOTES.get(pick.link, LINK_NOTES["unchecked"])
            text = "Store search" if pick.link == "search" else "Product page"
            parts.append(
                f'<br><a href="{_e(url)}" rel="noopener noreferrer nofollow">{_e(text)}: '
                f'{_e(pick.store)}</a> <span class="muted">({_e(note)})</span>'
            )
        parts.append("</li>")
        return "".join(parts)

    def _plan_card(self, session: Session, items: Mapping[str, Item]) -> str:
        plan = session.plan
        parts = ['<section class="card" aria-labelledby="plan">']
        if session.mode == "in-person":
            parts.append('<h2 id="plan">Your plan</h2><div class="strip">')
            parts.append(f"<p><strong>Stores:</strong> {_e(', '.join(session.stores))}</p>")
        else:
            parts.append('<h2 id="plan">Your picks</h2><div class="strip">')
        if session.wants:
            parts.append(f"<p><strong>You asked for:</strong> {_e(session.wants)}</p>")
        if session.style:
            parts.append(f"<p><strong>Style:</strong> {_e(session.style)}</p>")
        parts.append("</div>")
        if session.mode == "in-person":
            parts.append(
                '<p class="muted">Likely finds from what these stores usually carry, not live '
                "stock.</p>"
            )
        for store in dict.fromkeys(p.store for p in plan.picks):
            rows = "".join(
                self._pick_row(session, p, items) for p in plan.picks if p.store == store
            )
            parts.append(f'<h3>{_e(store)}</h3><ul class="rows">{rows}</ul>')
        if not plan.picks:
            parts.append("<p>Nothing fits this budget at these stores.</p>")
        if plan.tips:
            tips = "".join(f"<li>{_e(t)}</li>" for t in plan.tips)
            parts.append(f"<h3>Tips</h3><ul>{tips}</ul>")
        source = _source_text(plan.source, "Planned")
        if source:
            parts.append(f'<p class="muted">{_e(source)}</p>')
        parts.append(_notes(plan.warnings))
        parts.append("</section>")
        return "".join(parts)

    def _finds_card(
        self, token: str, session: Session, items: Mapping[str, Item], skip: str
    ) -> str:
        finds = [f for f in reversed(session.finds) if f.ref != skip]
        if not finds:
            return ""
        rows = []
        for find in finds:
            action = ""
            if find.bought:
                action = self._bought_form(token, session, find, False)
            elif find.price <= session.remaining:
                action = self._bought_form(token, session, find, True)
            state = ' <span class="badge status-available">Bought</span>' if find.bought else ""
            rows.append(
                f'<li class="key-item">{self._verdict_body(session, find, items)}{state}'
                f'<div class="actions">{action}</div></li>'
            )
        return (
            '<section class="card" aria-labelledby="finds"><h2 id="finds">Your finds</h2>'
            f'<ul class="key-list">{"".join(rows)}</ul></section>'
        )

    def _delete_form(self, token: str, session: Session) -> str:
        return (
            '<details class="card"><summary><h2>Delete this session</h2>'
            '<span class="muted">Removes its plan and finds for good.</span></summary>'
            '<div class="fold">'
            f'<form method="post" action="/shop/sessions/{_e(session.ref)}/delete">'
            f"{self._csrf(token)}"
            '<button type="submit" class="danger">Delete this shopping session</button></form>'
            "</div></details>"
        )

    def _render_session(
        self,
        request: Request,
        session: Session,
        items: Mapping[str, Item],
        *,
        latest: str = "",
        error: ShopInputError | None = None,
        values: Mapping[str, str] | None = None,
        status_code: int = 200,
    ) -> Response:
        token = self._token(request)
        parts = [
            '<a class="crumb" href="/shop">All shopping sessions</a>',
            f"<h1>{_e(_session_title(session))}</h1>",
            _notice(request),
        ]
        if error is not None and not error.field:
            parts.append(_error_card(error.message))
        shown = ""
        if latest:
            try:
                parts.append(self._verdict_card(token, session, session.find(latest), items))
                shown = latest
            except ShopNotFoundError:
                pass
        parts.append(self._budget_card(session))
        if session.mode == "in-person":
            parts.append(self._judge_form(token, session, error, values or {}))
        parts.append(self._plan_card(session, items))
        if session.mode == "in-person":
            parts.append(self._finds_card(token, session, items, shown))
        parts.append(self._delete_form(token, session))
        return self.pages.render(
            request, _session_title(session), "".join(parts), token, status_code
        )

    @staticmethod
    def _session_rows(sessions: Sequence[Session]) -> str:
        if not sessions:
            return '<p class="empty">No shopping sessions yet.</p>'
        rows = []
        for s in sessions:
            where = MODE_TEXT.get(s.mode, s.mode)
            stores = f" at {', '.join(s.stores)}" if s.mode == "in-person" else ""
            left = (
                f", {s.money(s.remaining)} left"
                if s.mode == "in-person"
                else f", {len(s.plan.picks)} pick(s)"
            )
            rows.append(
                f'<li class="item-row"><div><a href="/shop/sessions/{_e(s.ref)}">'
                f"{_e(f'Shopping {where}{stores}')}</a><br>"
                f'<span class="muted">{_e(s.created[:10])} · {_e(s.money(s.budget))} '
                f"budget{_e(left)}</span></div></li>"
            )
        return f'<ul class="item-list">{"".join(rows)}</ul>'

    async def _render_index(
        self,
        request: Request,
        shopping: UserShopping,
        values: Mapping[str, str] | None = None,
        error: ShopInputError | None = None,
        status_code: int = 200,
    ) -> Response:
        token = self._token(request)
        context = await run_in_threadpool(shopping.context)
        values = values or {"style": context.style}
        sessions = await run_in_threadpool(shopping.sessions)
        body = f"""<div class="page-head"><div><h1>Shopping</h1>
<p>Spend on what your closet is missing.</p></div>
<p class="actions"><a class="btn secondary" href="/shop/online">Shop online</a></p></div>
{_notice(request)}{_error_card(error.message) if error and not error.field else ""}
{self._in_person_form(token, values, error)}
<section class="card" aria-labelledby="sessions">
<h2 id="sessions">Your shopping sessions</h2>
{self._session_rows(sessions)}
</section>"""
        return self.pages.render(request, "Shopping", body, token, status_code)

    async def _render_online(
        self,
        request: Request,
        shopping: UserShopping,
        values: Mapping[str, str] | None = None,
        error: ShopInputError | None = None,
        status_code: int = 200,
    ) -> Response:
        token = self._token(request)
        context = await run_in_threadpool(shopping.context)
        values = values or {"style": context.style, "suggest": "1"}
        body = f"""<a class="crumb" href="/shop">Shop in person, or see your sessions</a>
<h1>Shop online</h1>
{_error_card(error.message) if error and not error.field else ""}
{self._online_form(token, values, error)}"""
        return self.pages.render(request, "Shop online", body, token, status_code)

    # ---- routes ------------------------------------------------------------------------------

    async def index(self, request: Request) -> Response:
        shopping = self._user(request)
        if shopping is None or self._other_user(request):
            return forbidden()
        return await self._render_index(request, shopping)

    async def alias(self, request: Request) -> Response:
        if self._user(request) is None or self._other_user(request):
            return forbidden()
        return self._redirect("/shop")

    async def online(self, request: Request) -> Response:
        shopping = self._user(request)
        if shopping is None or self._other_user(request):
            return forbidden()
        return await self._render_online(request, shopping)

    async def start(self, request: Request) -> Response:
        shopping = self._user(request)
        if shopping is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            raw = {
                key: str(form.get(key) or "")
                for key in ("mode", "budget", "stores", "wants", "style", "suggest")
            }
        finally:
            await form.close()
        try:
            session = await run_in_threadpool(shopping.start, raw)
        except ShopInputError as e:
            if raw["mode"].strip().lower() == "online":
                return await self._render_online(request, shopping, raw, e, e.status)
            return await self._render_index(request, shopping, raw, e, e.status)
        return self._redirect(f"/shop/sessions/{session.ref}")

    async def session(self, request: Request) -> Response:
        shopping = self._user(request)
        if shopping is None or self._other_user(request):
            return forbidden()
        try:
            session = await run_in_threadpool(shopping.session, request.path_params["ref"])
        except ShopNotFoundError:
            return not_found()
        items = await run_in_threadpool(shopping.items_by_id)
        latest = request.query_params.get("find", "")
        return self._render_session(request, session, items, latest=latest)

    async def judge(self, request: Request) -> Response:
        shopping = self._user(request)
        if shopping is None:
            return forbidden()
        ref = request.path_params["ref"]
        try:
            session = await run_in_threadpool(shopping.session, ref)
        except ShopNotFoundError:
            return not_found()
        form = await request.form()
        upload_error: ShopInputError | None = None
        files: list[tuple[str, str, bytes]] = []
        try:
            if self._other_user(request, form):
                return forbidden()
            raw = {key: str(form.get(key) or "") for key in ("find", "price")}
            parts = [
                part
                for part in form.getlist("photo")
                if isinstance(part, UploadFile) and (part.filename or part.size != 0)
            ]
            if len(parts) > 1:
                upload_error = ShopInputError("Add one photo per find.", "photo", 413)
            else:
                for part in parts:
                    # One byte over the limit is enough for check_upload to refuse it.
                    data = await part.read(MAX_PHOTO_BYTES + 1)
                    files.append((part.filename or "", part.content_type or "", data))
        finally:
            await form.close()
        items = await run_in_threadpool(shopping.items_by_id)
        photos: list[tuple[str, bytes]] = []
        if upload_error is None and files:
            try:
                photos = check_upload(files)
            except UploadError as e:
                upload_error = ShopInputError(e.message, "photo", e.status)
        if upload_error is not None:
            return self._render_session(
                request,
                session,
                items,
                error=upload_error,
                values=raw,
                status_code=upload_error.status,
            )
        try:
            session, find = await run_in_threadpool(shopping.judge, ref, raw, photos)
        except ShopNotFoundError:
            return not_found()
        except ShopInputError as e:
            return self._render_session(
                request, session, items, error=e, values=raw, status_code=e.status
            )
        return self._redirect(f"/shop/sessions/{session.ref}?find={find.ref}#verdict")

    async def _bought(self, request: Request, bought: bool) -> Response:
        shopping = self._user(request)
        if shopping is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
        finally:
            await form.close()
        ref = request.path_params["ref"]
        find_ref = request.path_params["find"]
        try:
            session = await run_in_threadpool(shopping.set_bought, ref, find_ref, bought)
        except ShopNotFoundError:
            return not_found()
        except ShopInputError as e:
            try:
                session = await run_in_threadpool(shopping.session, ref)
            except ShopNotFoundError:
                return not_found()
            items = await run_in_threadpool(shopping.items_by_id)
            return self._render_session(request, session, items, error=e, status_code=e.status)
        notice = "bought" if bought else "unbought"
        return self._redirect(f"/shop/sessions/{session.ref}?notice={notice}")

    async def bought(self, request: Request) -> Response:
        return await self._bought(request, True)

    async def unbought(self, request: Request) -> Response:
        return await self._bought(request, False)

    async def delete(self, request: Request) -> Response:
        shopping = self._user(request)
        if shopping is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
        finally:
            await form.close()
        try:
            await run_in_threadpool(shopping.delete, request.path_params["ref"])
        except ShopNotFoundError:
            return not_found()
        return self._redirect("/shop?notice=deleted")

    @staticmethod
    def _photo_response(path: Path) -> Response:
        return FileResponse(
            path,
            media_type=PHOTO_TYPES[path.suffix],
            headers={**SECURITY_HEADERS, "Cache-Control": "private, no-store"},
        )

    async def photo(self, request: Request) -> Response:
        shopping = self._user(request)
        if shopping is None:
            return forbidden()
        try:
            path = await run_in_threadpool(shopping.photo_file, request.path_params["name"])
        except ShopNotFoundError:
            return not_found()
        return self._photo_response(path)

    def routes(self) -> list[Route]:
        return [
            Route("/shop", self.index, methods=["GET"]),
            Route("/shopping", self.alias, methods=["GET"]),
            Route("/shop/online", self.online, methods=["GET"]),
            Route("/shop/sessions", self.start, methods=["POST"]),
            Route("/shop/sessions/{ref}", self.session, methods=["GET"]),
            Route("/shop/sessions/{ref}/finds", self.judge, methods=["POST"]),
            Route("/shop/sessions/{ref}/finds/{find}/bought", self.bought, methods=["POST"]),
            Route("/shop/sessions/{ref}/finds/{find}/unbought", self.unbought, methods=["POST"]),
            Route("/shop/sessions/{ref}/delete", self.delete, methods=["POST"]),
            Route("/shop/photos/{name}", self.photo, methods=["GET"]),
        ]

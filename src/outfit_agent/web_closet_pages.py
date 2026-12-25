"""Closet pages for `outfit web`: list, add by hand, add from a photo (with review), item detail,
edits, notes, statuses, the laundry reset, and the photo routes.

Every route runs behind the same Access and CSRF guards as the rest of the app (see `web.py`)
and reads only the signed-in user's own closet (`web_closet.UserCloset`). Items and photos are
addressed by random refs and names, so another user's URL is a 404 here. Pages are plain HTML
forms that work without JavaScript.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import FileResponse, RedirectResponse, Response
from starlette.routing import Route

from .csrf import FIELD as CSRF_FIELD
from .intake import Proposal
from .items import STATUSES, Item, ItemError
from .secrets_box import SecretError
from .theme import FORMALITY_WORDS, WARMTH_WORDS, facts, tag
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
    KEY_ERROR_NOTE,
    MAX_PHOTO_BYTES,
    MAX_PHOTOS,
    PHOTO_TYPES,
    ClosetEntry,
    ClosetNotFoundError,
    UploadError,
    UserCloset,
    check_photo_count,
    check_upload,
)
from .web_store import small_number

CATEGORY_LABELS = {
    "top": "Top (shirt, tee, blouse)",
    "layer": "Layer (sweater, hoodie, cardigan, fleece)",
    "outerwear": "Outerwear (jacket, coat)",
    "bottom": "Bottom (pants, jeans, shorts, skirt)",
    "dress": "Dress or one-piece",
    "shoes": "Shoes",
    "accessory": "Accessory (hat, scarf, belt)",
}
CATEGORY_GROUPS = {
    "top": "Tops",
    "layer": "Layers",
    "outerwear": "Outerwear",
    "bottom": "Bottoms",
    "dress": "Dresses and one-pieces",
    "shoes": "Shoes",
    "accessory": "Accessories",
}
WARMTH_LABELS = {
    1: "1: tank top, shorts",
    2: "2: tee, light shirt",
    3: "3: sweater, jeans",
    4: "4: warm jacket",
    5: "5: winter parka",
}
FORMALITY_LABELS = {
    1: "1: athletic or lounge",
    2: "2: casual",
    3: "3: smart casual",
    4: "4: business",
    5: "5: formal",
}
STATUS_LABELS = {
    "available": "Available",
    "laundry": "In the laundry",
    "away": "Away (lent out, in storage, at another home)",
    "retired": "Retired (kept for the record, never picked)",
}
STATUS_SHORT = {name: label.split(" (")[0] for name, label in STATUS_LABELS.items()}
TEXT_INPUTS = (
    ("kind", "Kind", "e.g. fleece pullover, chinos"),
    ("pattern", "Pattern", "e.g. solid, striped"),
    ("material", "Material", "e.g. 100% cotton"),
    ("brand", "Brand", ""),
    ("size", "Size", ""),
    ("care", "Care", "e.g. machine wash cold"),
)
FORM_FIELDS = (
    "name", "category", "kind", "colors", "pattern", "material", "brand", "size", "warmth",
    "formality", "care", "notes",
)  # fmt: skip
NOTICES = {
    "added": "Item added to your closet.",
    "updated": "Changes saved.",
    "noted": "Note added.",
    "status": "Status updated.",
    "discarded": "Photo proposal discarded; nothing was added.",
}


def _values(item: Item | None = None, fields: Mapping[str, object] | None = None) -> dict:
    """Form values (strings and a bool) from an item and/or a proposal's cleaned fields."""
    base: dict[str, object] = {}
    if item is not None:
        base = item.to_dict()
    if fields:
        base.update(fields)
    colors = base.get("colors") or []
    return {
        "name": str(base.get("name") or ""),
        "category": str(base.get("category") or ""),
        "kind": str(base.get("kind") or ""),
        "colors": ", ".join(colors) if isinstance(colors, list) else str(colors),
        "pattern": str(base.get("pattern") or ""),
        "material": str(base.get("material") or ""),
        "brand": str(base.get("brand") or ""),
        "size": str(base.get("size") or ""),
        "warmth": str(base.get("warmth") or 2),
        "formality": str(base.get("formality") or 2),
        "waterproof": bool(base.get("waterproof")),
        "care": str(base.get("care") or ""),
        "notes": str(base.get("notes") or ""),
    }


def _options(choices: Mapping[object, str], selected: str, placeholder: str = "") -> str:
    out = [f'<option value="">{_e(placeholder)}</option>'] if placeholder else []
    for value, label in choices.items():
        mark = " selected" if str(value) == selected else ""
        out.append(f'<option value="{_e(str(value))}"{mark}>{_e(label)}</option>')
    return "".join(out)


def _item_inputs(values: Mapping[str, object], *, category: bool, prefix: str = "") -> str:
    """The labelled controls shared by the add, review and edit forms."""

    def v(name: str) -> str:
        return _e(str(values.get(name, "")))

    pid = f"{prefix}-" if prefix else ""

    def field(control: str, wide: bool = False) -> str:
        return f'<div class="field{" wide" if wide else ""}">{control}</div>'

    parts = [
        '<div class="fields">',
        field(
            f'<label for="{pid}name">Name</label>'
            f'<input id="{pid}name" name="name" type="text" required maxlength="120" '
            f'value="{v("name")}" placeholder="e.g. Navy merino crew sweater">',
            wide=True,
        ),
    ]
    if category:
        choices = _options(CATEGORY_LABELS, str(values.get("category", "")), "Choose a category")
        parts.append(
            field(
                f'<label for="{pid}category">Category</label>'
                f'<select id="{pid}category" name="category" required>{choices}</select>',
                wide=True,
            )
        )
    checked = " checked" if values.get("waterproof") else ""
    parts += [
        field(
            f'<label for="{pid}warmth">Warmth</label>'
            f'<select id="{pid}warmth" name="warmth">'
            f"{_options(WARMTH_LABELS, str(values.get('warmth', '2')))}</select>"
        ),
        field(
            f'<label for="{pid}formality">Formality</label>'
            f'<select id="{pid}formality" name="formality">'
            f"{_options(FORMALITY_LABELS, str(values.get('formality', '2')))}</select>"
        ),
        field(
            f'<label for="{pid}colors">Colors</label>'
            f'<input id="{pid}colors" name="colors" type="text" maxlength="200" '
            f'value="{v("colors")}" placeholder="e.g. navy, white">',
            wide=True,
        ),
        field(
            f'<label class="check" for="{pid}waterproof">'
            f'<input id="{pid}waterproof" name="waterproof" type="checkbox" value="yes"{checked}> '
            "Waterproof (fine in the rain)</label>",
            wide=True,
        ),
    ]
    for name, label, hint in TEXT_INPUTS:
        placeholder = f' placeholder="{_e(hint)}"' if hint else ""
        parts.append(
            field(
                f'<label for="{pid}{name}">{_e(label)}</label>'
                f'<input id="{pid}{name}" name="{name}" type="text" maxlength="200" '
                f'value="{v(name)}"{placeholder}>'
            )
        )
    parts.append(
        field(
            f'<label for="{pid}notes">Notes</label>'
            f'<textarea id="{pid}notes" name="notes" maxlength="2000" '
            f'placeholder="Fit, comfort, what it goes with">{v("notes")}</textarea>',
            wide=True,
        )
    )
    parts.append("</div>")
    return "".join(parts)


def _form_values(form: Mapping[str, object]) -> dict[str, object]:
    """Item fields from a submitted form. An unticked checkbox sends nothing, so waterproof is
    whether the box was sent."""
    raw: dict[str, object] = {}
    for name in FORM_FIELDS:
        value = form.get(name)
        if isinstance(value, str):
            raw[name] = value
    raw["waterproof"] = isinstance(form.get("waterproof"), str)
    if not str(raw.get("category", "x")).strip():
        raw.pop("category")  # the "Choose a category" placeholder: clean_fields says it's needed
    return raw


def _error_card(message: str) -> str:
    return (
        '<section class="card err" role="alert" aria-labelledby="form-error">'
        '<h2 id="form-error">Not saved</h2>'
        f"<p>{_e(message)}</p></section>"
    )


def _notice(request: Request) -> str:
    text = NOTICES.get(request.query_params.get("notice", ""))
    return f'<p class="card ok" role="status">{_e(text)}</p>' if text else ""


def _photo_url(name: str) -> str:
    return f"/closet/photos/{name}"


def _status_badge(status: str) -> str:
    return f'<span class="badge status-{_e(status)}">{_e(STATUS_SHORT.get(status, status))}</span>'


class ClosetPages:
    def __init__(self, pages: Pages, llm_post: Callable[..., bytes] | None = None):
        self.pages = pages
        self.llm_post = llm_post

    # ---- helpers -----------------------------------------------------------------------------

    def _closet(self, request: Request) -> UserCloset | None:
        identity = identity_of(request)
        if not identity.is_user:
            return None
        return UserCloset(self.pages.storage.for_user(identity))

    def _token(self, request: Request) -> str:
        return self.pages.tokens.issue(identity_of(request))

    def _csrf(self, token: str) -> str:
        return f'<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">'

    @staticmethod
    def _redirect(url: str) -> Response:
        return RedirectResponse(url, status_code=303, headers=SECURITY_HEADERS)

    def _other_user(self, request: Request, *sources: Mapping[str, object]) -> bool:
        return _targets_other_user(identity_of(request), request.query_params, *sources)

    def _upload_form(self, token: str) -> str:
        return f"""<form method="post" action="/closet/photos" enctype="multipart/form-data">
{self._csrf(token)}
<label for="photo">Photo of the item or its tag</label>
<input id="photo" name="photo" type="file" accept="image/jpeg,image/png,image/webp" multiple
 required aria-describedby="photo-hint">
<p class="muted" id="photo-hint">JPEG, PNG or WebP, up to {MAX_PHOTOS} photos (the item and its
tags). iPhone HEIC photos need converting to JPEG first.</p>
<label for="photo-description">Anything to add (optional)</label>
<input id="photo-description" name="description" type="text" maxlength="500"
 placeholder="e.g. runs a bit large">
<div class="actions"><button type="submit">Upload photo</button></div>
</form>"""

    # ---- list --------------------------------------------------------------------------------

    async def index(self, request: Request) -> Response:
        closet = self._closet(request)
        if closet is None or self._other_user(request):
            return forbidden()
        status = request.query_params.get("status", "").strip().lower()
        if status and status not in STATUSES:
            status = ""
        everything = await run_in_threadpool(closet.entries)
        counts = dict.fromkeys(STATUSES, 0)
        for entry in everything:
            counts[entry.item.status] = counts.get(entry.item.status, 0) + 1
        shown = [e for e in everything if not status or e.item.status == status]
        token = self._token(request)

        all_current = "" if status else ' aria-current="page"'
        filters = [f'<a href="/closet"{all_current}>All ({len(everything)})</a>']
        for name in STATUSES:
            if not counts[name] and name != status:
                continue
            current = ' aria-current="page"' if name == status else ""
            filters.append(
                f'<a href="/closet?status={name}"{current}>'
                f"{_e(STATUS_SHORT[name])} ({counts[name]})</a>"
            )
        if shown:
            listing = "".join(self._group(name, shown) for name in CATEGORY_GROUPS)
        elif everything:
            listing = '<p class="empty">Nothing with this status.</p>'
        else:
            listing = (
                '<p class="empty">Your closet is empty. <a href="/closet/add">Add your first '
                "item</a> by hand or from a photo.</p>"
            )
        laundry = counts["laundry"]
        plural = "" if laundry == 1 else "s"
        laundry_card = (
            f"""<section class="card" aria-labelledby="laundry-day">
<div class="card-head"><h2 id="laundry-day">Laundry day</h2>
<p class="muted">{laundry} item{plural} in the laundry.</p></div>
<form method="post" action="/closet/laundry/reset">
{self._csrf(token)}
<button type="submit" class="secondary">Mark all laundry clean and available</button>
</form>
</section>"""
            if laundry
            else ""
        )
        filter_nav = (
            f'<nav class="filters" aria-label="Filter by status">{" ".join(filters)}</nav>'
            if everything
            else ""
        )
        body = f"""<div class="page-head"><div><h1>Your closet</h1>
<p>{counts["available"]} of {len(everything)} ready to wear</p></div>
<p class="actions"><a class="btn" href="/closet/add">Add item</a></p></div>
{_notice(request)}{self._reset_notice(request)}
{filter_nav}
{listing}
{laundry_card}
<details class="card">
<summary><h2>Add from a photo</h2>
<span class="muted">Your AI key reads the photo and fills in the details for you to check.</span>
</summary>
<div class="fold">{self._upload_form(token)}</div>
</details>
"""
        return self.pages.render(request, "Closet", body, token=token)

    @staticmethod
    def _reset_notice(request: Request) -> str:
        n = small_number(request.query_params.get("reset", ""))
        if n is None:
            return ""
        return (
            f'<p class="card ok" role="status">{n} item{"" if n == 1 else "s"} moved from the '
            "laundry back to available.</p>"
        )

    def _group(self, category: str, entries: Sequence[ClosetEntry]) -> str:
        rows = [self._list_row(e) for e in entries if e.item.category == category]
        if not rows:
            return ""
        return (
            f'<section aria-labelledby="group-{category}"><h2 class="rack-head" '
            f'id="group-{category}">{CATEGORY_GROUPS[category]} <span>{len(rows)}</span></h2>'
            f'<ul class="rack">{"".join(rows)}</ul></section>'
        )

    @staticmethod
    def _list_row(entry: ClosetEntry) -> str:
        item = entry.item
        badge = "" if item.status == "available" else _status_badge(item.status)
        return (
            f"<li>{tag(item)}"
            f'<a href="/closet/items/{_e(entry.ref)}">{_e(item.name)}</a> '
            f'<span class="muted">{_e(facts(item))}</span> '
            f'<span class="rack-foot"><span class="code">{_e(item.id)}</span> '
            f"{badge}</span></li>"
        )

    # ---- add by hand ---------------------------------------------------------------------------

    def _render_add(
        self,
        request: Request,
        values: Mapping[str, object] | None = None,
        *,
        error: str = "",
        status_code: int = 200,
    ) -> Response:
        token = self._token(request)
        body = f"""<a class="crumb" href="/closet">Back to closet</a>
<h1>Add an item</h1>
{_notice(request)}{_error_card(error) if error else ""}
<section class="card" aria-labelledby="manual">
<div class="card-head"><h2 id="manual">Add by hand</h2>
<p class="muted">Works without any AI key.</p></div>
<form method="post" action="/closet/items">
{self._csrf(token)}
{_item_inputs(values or _values(), category=True)}
<div class="actions">
<button type="submit">Add item</button>
</div>
</form>
</section>
<section class="card" aria-labelledby="from-photo">
<div class="card-head"><h2 id="from-photo">Add from a photo</h2>
<p class="muted">Your own AI key reads the photo and proposes the details; you review them before
anything is saved.</p></div>
{self._upload_form(token)}
</section>
"""
        return self.pages.render(request, "Add an item", body, token=token, status_code=status_code)

    async def add_page(self, request: Request) -> Response:
        if self._closet(request) is None or self._other_user(request):
            return forbidden()
        return self._render_add(request)

    async def create(self, request: Request) -> Response:
        closet = self._closet(request)
        if closet is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            raw = _form_values(form)
            pending = [p for p in form.getlist("pending") if isinstance(p, str) and p]
        finally:
            await form.close()
        try:
            entry = await run_in_threadpool(closet.add, raw, pending)
        except (ItemError, ClosetNotFoundError) as e:
            message = (
                str(e)
                if isinstance(e, ItemError)
                else "That photo upload has expired; upload it again."
            )
            values = {**_values(), **raw}
            if pending:
                valid = await run_in_threadpool(_still_pending, closet, pending)
                return self._render_review(request, values, valid, error=message, status_code=422)
            return self._render_add(request, values, error=message, status_code=422)
        return self._redirect(f"/closet/items/{entry.ref}?notice=added")

    # ---- add from a photo ------------------------------------------------------------------------

    def _render_review(
        self,
        request: Request,
        values: Mapping[str, object],
        pending: Sequence[str],
        *,
        proposal: Proposal | None = None,
        problem: str = "",
        match_ref: str | None = None,
        skipped: Sequence[str] = (),
        error: str = "",
        status_code: int = 200,
    ) -> Response:
        token = self._token(request)
        previews = "".join(
            f'<img class="preview" src="/closet/pending/{_e(name)}" alt="Uploaded photo '
            f'{n}" width="160" height="160">'
            for n, name in enumerate(pending, 1)
        )
        hidden = "".join(f'<input type="hidden" name="pending" value="{_e(n)}">' for n in pending)
        info = []
        if proposal is not None:
            source = f" by {_e(source_text(proposal.source))}" if proposal.source else ""
            info.append(
                f"<p>Proposed{source} from your photo. Check every field, change anything that's "
                "wrong, then save. Nothing is in your closet until you do.</p>"
            )
            if proposal.unsure:
                info.append(
                    f'<p class="muted">The model was unsure about: '
                    f"{_e(', '.join(proposal.unsure))}.</p>"
                )
            if proposal.tag_text:
                info.append(f'<p class="muted">Tag text read: {_e(proposal.tag_text)}</p>')
            if match_ref:
                reason = f" ({_e(proposal.match_reason)})" if proposal.match_reason else ""
                info.append(
                    f'<p class="card note">This may already be in your closet: '
                    f'<a href="/closet/items/{_e(match_ref)}">{_e(proposal.match_id)}</a>'
                    f"{reason}. Saving here adds a separate item.</p>"
                )
        if problem:
            info.append(f'<p class="card note" role="status">{_e(problem)}</p>')
        if skipped:
            info.append(
                f'<p class="muted">Skipped saved providers that can\'t read photos here: '
                f"{_e(', '.join(skipped))}.</p>"
            )
        body = f"""<h1>Review the new item</h1>
{_error_card(error) if error else ""}
<section class="card" aria-labelledby="review">
<h2 id="review">Proposed details</h2>
<div class="previews">{previews}</div>
{"".join(info)}
<form method="post" action="/closet/items">
{self._csrf(token)}{hidden}
{_item_inputs(values, category=True)}
<div class="actions">
<button type="submit">Save to closet</button>
</div>
</form>
</section>
<section class="card" aria-labelledby="not-this">
<h2 id="not-this">Not right?</h2>
<form method="post" action="/closet/proposal/discard">
{self._csrf(token)}{hidden}
<button type="submit" class="danger">Discard this proposal</button>
</form>
</section>
"""
        return self.pages.render(
            request, "Review the new item", body, token=token, status_code=status_code
        )

    async def upload(self, request: Request) -> Response:
        closet = self._closet(request)
        if closet is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            parts = [
                part
                for part in form.getlist("photo")
                if isinstance(part, UploadFile) and (part.filename or part.size != 0)
            ]
            files: list[tuple[str, str, bytes]] = []
            try:
                check_photo_count(len(parts))  # before reading any of them
                for part in parts:
                    # One byte over the limit is enough for check_upload to refuse it.
                    data = await part.read(MAX_PHOTO_BYTES + 1)
                    files.append((part.filename or "", part.content_type or "", data))
            except UploadError as e:
                return self._render_add(request, error=e.message, status_code=e.status)
            description = str(form.get("description") or "")[:500]
        finally:
            await form.close()
        try:
            photos = check_upload(files)
        except UploadError as e:
            return self._render_add(request, error=e.message, status_code=e.status)

        pending = await run_in_threadpool(closet.stash, photos)
        key_error = False
        try:
            keys = await run_in_threadpool(closet.store.credentials)
        except SecretError:  # saved under another APP_SECRET_KEY
            keys, key_error = [], True
        with self.pages.redactor.protect(*(k.api_key for k in keys)):
            result = await run_in_threadpool(
                closet.intake, pending, description, keys, self.pages.catalog, self.llm_post
            )
        proposal, problem = result.proposal, result.problem
        if key_error and proposal is None and not closet.store.profile_down:
            problem = KEY_ERROR_NOTE
        match_ref = None
        if proposal is not None and proposal.match_id:
            match_ref = await run_in_threadpool(closet.match_ref, proposal.match_id)
        values = _values(fields=proposal.fields if proposal else None)
        if proposal is None and description:
            values["notes"] = description
        return self._render_review(
            request,
            values,
            pending,
            proposal=proposal,
            problem=problem,
            match_ref=match_ref,
            skipped=result.skipped,
        )

    async def discard(self, request: Request) -> Response:
        closet = self._closet(request)
        if closet is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            pending = [p for p in form.getlist("pending") if isinstance(p, str)]
        finally:
            await form.close()
        await run_in_threadpool(closet.discard, pending)
        return self._redirect("/closet/add?notice=discarded")

    # ---- one item ------------------------------------------------------------------------------

    def _render_item(
        self,
        request: Request,
        entry: ClosetEntry,
        *,
        values: Mapping[str, object] | None = None,
        error: str = "",
        status_code: int = 200,
    ) -> Response:
        token = self._token(request)
        item = entry.item
        base = f"/closet/items/{_e(entry.ref)}"
        photos = "".join(
            f'<a href="{_e(_photo_url(name))}"><img class="preview" src="{_e(_photo_url(name))}" '
            f'alt="{_e(item.name)}, photo {n}" width="160" height="160"></a>'
            for n, name in enumerate(item.photos, 1)
        ) or tag(item)
        notes = f"<p>{_e(item.notes)}</p>" if item.notes else '<p class="muted">No notes yet.</p>'
        rows = (
            ("Category", CATEGORY_LABELS.get(item.category, item.category).split(" (")[0]),
            ("Kind", item.kind),
            ("Colors", ", ".join(item.colors)),
            ("Pattern", item.pattern),
            ("Material", item.material),
            ("Brand", item.brand),
            ("Size", item.size),
            ("Warmth", WARMTH_WORDS.get(item.warmth, "")),
            ("Formality", FORMALITY_WORDS.get(item.formality, "")),
            ("Waterproof", "Yes" if item.waterproof else ""),
            ("Care", item.care),
        )
        details = "".join(
            f"<div><dt>{label}</dt><dd>{_e(value)}</dd></div>" for label, value in rows if value
        )
        body = f"""<a class="crumb" href="/closet">Back to closet</a>
<div class="page-head"><div><h1>{_e(item.name)}</h1>
<p><span class="code">{_e(item.id)}</span> {_status_badge(item.status)}</p></div></div>
{_notice(request)}{_error_card(error) if error else ""}
<section class="card" aria-labelledby="about">
<div class="card-head"><h2 id="about">About this item</h2>
<div class="previews">{photos}</div></div>
<dl class="facts">{details}</dl>
<h3>Notes</h3>
{notes}
<form method="post" action="{base}/note">
{self._csrf(token)}
<label for="note">Add a note</label>
<input id="note" name="note" type="text" maxlength="500" required
 placeholder="e.g. slightly boxy fit">
<div class="actions"><button type="submit" class="secondary">Add note</button></div>
</form>
</section>
<section class="card" aria-labelledby="where">
<h2 id="where">Where is it?</h2>
<form method="post" action="{base}/status">
{self._csrf(token)}
<label for="status">Status</label>
<select id="status" name="status">{_options(STATUS_LABELS, item.status)}</select>
<div class="actions"><button type="submit">Update status</button></div>
</form>
</section>
<details class="card"{" open" if values else ""}>
<summary><h2>Edit details</h2>
<span class="muted">Everything except the category, which is part of the item's ID.</span></summary>
<div class="fold"><form method="post" action="{base}">
{self._csrf(token)}
{_item_inputs(values or _values(item), category=False, prefix="edit")}
<div class="actions"><button type="submit">Save changes</button></div>
</form>
<p class="muted">Wrong category? Add the item again under the right one and retire this one.</p>
</div>
</details>
"""
        return self.pages.render(request, item.name, body, token=token, status_code=status_code)

    async def item(self, request: Request) -> Response:
        closet = self._closet(request)
        if closet is None or self._other_user(request):
            return forbidden()
        try:
            entry = await run_in_threadpool(closet.entry, request.path_params["ref"])
        except ClosetNotFoundError:
            return not_found()
        return self._render_item(request, entry)

    async def _item_post(
        self,
        request: Request,
        action: Callable[[UserCloset, str, Mapping[str, object]], ClosetEntry],
        notice: str,
        keep_values: bool = False,
    ) -> Response:
        closet = self._closet(request)
        if closet is None:
            return forbidden()
        ref = request.path_params["ref"]
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            data: dict[str, object] = dict(_form_values(form))
            for name in ("note", "status"):
                value = form.get(name)
                if isinstance(value, str):
                    data[name] = value
        finally:
            await form.close()
        try:
            await run_in_threadpool(action, closet, ref, data)
        except ClosetNotFoundError:
            return not_found()
        except ItemError as e:
            try:
                entry = await run_in_threadpool(closet.entry, ref)
            except ClosetNotFoundError:
                return not_found()
            values = None
            if keep_values:
                values = {**_values(entry.item), **data}
            return self._render_item(request, entry, values=values, error=str(e), status_code=422)
        return self._redirect(f"/closet/items/{ref}?notice={notice}")

    async def update(self, request: Request) -> Response:
        return await self._item_post(
            request, lambda c, ref, data: c.update(ref, data), "updated", keep_values=True
        )

    async def note(self, request: Request) -> Response:
        return await self._item_post(
            request, lambda c, ref, data: c.add_note(ref, str(data.get("note", ""))), "noted"
        )

    async def status(self, request: Request) -> Response:
        return await self._item_post(
            request,
            lambda c, ref, data: c.set_status(ref, str(data.get("status", ""))),
            "status",
        )

    async def reset_laundry(self, request: Request) -> Response:
        closet = self._closet(request)
        if closet is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
        finally:
            await form.close()
        count = await run_in_threadpool(closet.reset_laundry)
        return self._redirect(f"/closet?reset={count}")

    # ---- photos --------------------------------------------------------------------------------

    @staticmethod
    def _photo_response(path: Path) -> Response:
        return FileResponse(
            path,
            media_type=PHOTO_TYPES[path.suffix],
            headers={**SECURITY_HEADERS, "Cache-Control": "private, no-store"},
        )

    async def photo(self, request: Request) -> Response:
        closet = self._closet(request)
        if closet is None:
            return forbidden()
        try:
            path = await run_in_threadpool(closet.photo_file, request.path_params["name"])
        except ClosetNotFoundError:
            return not_found()
        return self._photo_response(path)

    async def pending_photo(self, request: Request) -> Response:
        closet = self._closet(request)
        if closet is None:
            return forbidden()
        try:
            path = await run_in_threadpool(closet.pending_file, request.path_params["name"])
        except ClosetNotFoundError:
            return not_found()
        return self._photo_response(path)

    def routes(self) -> list[Route]:
        return [
            Route("/closet", self.index, methods=["GET"]),
            Route("/closet/add", self.add_page, methods=["GET"]),
            Route("/closet/items", self.create, methods=["POST"]),
            Route("/closet/photos", self.upload, methods=["POST"]),
            Route("/closet/proposal/discard", self.discard, methods=["POST"]),
            Route("/closet/laundry/reset", self.reset_laundry, methods=["POST"]),
            Route("/closet/items/{ref}", self.item, methods=["GET"]),
            Route("/closet/items/{ref}", self.update, methods=["POST"]),
            Route("/closet/items/{ref}/note", self.note, methods=["POST"]),
            Route("/closet/items/{ref}/status", self.status, methods=["POST"]),
            Route("/closet/photos/{name}", self.photo, methods=["GET"]),
            Route("/closet/pending/{name}", self.pending_photo, methods=["GET"]),
        ]


def _still_pending(closet: UserCloset, names: Sequence[str]) -> list[str]:
    out = []
    for name in names:
        try:
            closet.pending_file(name)
        except ClosetNotFoundError:
            continue
        out.append(name)
    return out

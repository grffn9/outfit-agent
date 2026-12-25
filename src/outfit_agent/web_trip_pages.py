"""Trip pages for `outfit web`: plan a trip (where, when, plans, carry-on or not) and see what
to pack, what to wear on the way, an outfit for each day with its weather, and what the closet
is missing; revisit or delete saved trips.

Every route runs behind the same Access and CSRF guards as the rest of the app (see `web.py`)
and reads only the signed-in user's own trips (`web_trips.UserTrips`). Trips are addressed by
random refs, so another user's trip URL is a 404 here, and a request naming another user is a
403. Pages are plain HTML forms that work without JavaScript.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from .csrf import FIELD as CSRF_FIELD
from .items import Item
from .recommend import MAX_STYLE
from .theme import day_text, tag, thumbs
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
from .web_trips import (
    FORECAST_DAYS,
    MAX_DESTINATION,
    MAX_PLANS,
    MAX_TRIPS,
    SavedTrip,
    TripInputError,
    TripNotFoundError,
    Trips,
    UserTrips,
)

NOTICES = {"deleted": "Trip deleted."}
FORM_FIELDS = ("destination", "start", "end", "plans", "carry_on", "style")
BASIS_TEXT = {
    "forecast": "Weather: the forecast for your destination.",
    "typical": "Weather: typical for these dates, from past years at your destination.",
    "mixed": (
        f"Weather: the forecast for the first {FORECAST_DAYS} days from today, then typical "
        "weather from past years for the rest of the trip."
    ),
}
BEYOND_FORECAST = f" The trip is more than {FORECAST_DAYS} days out, beyond the forecast."


def _notice(request: Request) -> str:
    text = NOTICES.get(request.query_params.get("notice", ""))
    return f'<p class="card ok" role="status">{_e(text)}</p>' if text else ""


def _error_card(message: str, title: str = "Not planned") -> str:
    return (
        '<section class="card err" role="alert" aria-labelledby="trip-error">'
        f'<h2 id="trip-error">{_e(title)}</h2><p>{_e(message)}</p></section>'
    )


def _label(item_id: str, items: Mapping[str, Item]) -> str:
    item = items.get(item_id)
    return f"{item.name} ({item_id})" if item else item_id


def _item_list(ids: Sequence[str], items: Mapping[str, Item]) -> str:
    rows = []
    for i in ids:
        laundry = (
            ' <span class="badge status-laundry">wash first</span>'
            if i in items and items[i].status == "laundry"
            else ""
        )
        rows.append(
            f'<li class="item-row">{tag(items.get(i))}'
            f"<div>{_e(_label(i, items))}{laundry}</div></li>"
        )
    return f'<ul class="item-list">{"".join(rows)}</ul>'


def _notes(notes: Sequence[str]) -> str:
    if not notes:
        return ""
    lines = "".join(f"<li>{_e(n)}</li>" for n in notes)
    return f'<div class="card note" role="note"><ul>{lines}</ul></div>'


def _title(trip: SavedTrip) -> str:
    return f"Packing for {trip.place or trip.destination}"


def _span(trip: SavedTrip) -> str:
    """The dates and how long that is, as HTML."""
    nights = (trip.end - trip.start).days
    return (
        f"{day_text(trip.start, short=True)} to {day_text(trip.end, short=True)} "
        f"({len(trip.dates())} day{'s' if len(trip.dates()) != 1 else ''}, "
        f"{nights} night{'s' if nights != 1 else ''})"
    )


def _source_text(source: str) -> str:
    if source == "rules":
        return "Packed by the offline rules"
    if source:
        return f"Packed by {source_text(source)}"
    return ""


class TripPages:
    def __init__(self, pages: Pages, trips: Trips):
        self.pages = pages
        self.trips = trips

    # ---- helpers ---------------------------------------------------------------------------

    def _user(self, request: Request) -> UserTrips | None:
        identity = identity_of(request)
        if not identity.is_user:
            return None
        return self.trips.for_user(identity)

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
    def _field_error(error: TripInputError | None, name: str) -> tuple[str, str]:
        if error is None or error.field != name:
            return "", ""
        return (
            f' aria-invalid="true" aria-describedby="{name}-error"',
            f'<p class="field-error" id="{name}-error">{_e(error.message)}</p>',
        )

    # ---- pieces ------------------------------------------------------------------------------

    def _form(
        self, token: str, values: Mapping[str, str], error: TripInputError | None, today: date
    ) -> str:
        dest_attr, dest_err = self._field_error(error, "destination")
        start_attr, start_err = self._field_error(error, "start")
        end_attr, end_err = self._field_error(error, "end")
        plans_attr, plans_err = self._field_error(error, "plans")
        style_attr, style_err = self._field_error(error, "style")
        checked = " checked" if values.get("carry_on") else ""
        start = values.get("start") or (today + timedelta(days=1)).isoformat()
        end = values.get("end") or (today + timedelta(days=3)).isoformat()
        return f"""<section class="card" aria-labelledby="new-trip">
<div class="card-head"><h2 id="new-trip">Plan a trip</h2>
<p class="muted">Get a packing list from your closet, an outfit to travel in, an outfit for each
day and anything your closet is missing for your plans. Trips within {FORECAST_DAYS} days use the
forecast; trips further out use typical weather from past years.</p></div>
<form method="post" action="/trips">
{self._csrf(token)}
<div class="fields">
<div class="field wide">
<label for="trip-destination">Where are you going?</label>
<input id="trip-destination" name="destination" type="text" required
 maxlength="{MAX_DESTINATION}" placeholder="e.g. Burlington, VT"
 value="{_e(values.get("destination", ""))}"{dest_attr}>
{dest_err}
</div>
<div class="field">
<label for="trip-start">First day</label>
<input id="trip-start" name="start" type="date" required min="{today.isoformat()}"
 value="{_e(start)}"{start_attr}>
{start_err}
</div>
<div class="field">
<label for="trip-end">Last day</label>
<input id="trip-end" name="end" type="date" required min="{today.isoformat()}"
 value="{_e(end)}"{end_attr}>
{end_err}
</div>
</div>
<label for="trip-plans">Plans (optional)</label>
<textarea id="trip-plans" name="plans" maxlength="{MAX_PLANS}" rows="3"
 placeholder="e.g. formal wedding Saturday, brewery tour Sunday"{plans_attr}>
{_e(values.get("plans", ""))}</textarea>
{plans_err}
<label for="trip-style">Style you're going for (optional)</label>
<input id="trip-style" name="style" type="text" maxlength="{MAX_STYLE}"
 placeholder="e.g. smart casual" value="{_e(values.get("style", ""))}"{style_attr}>
{style_err}
<label class="check" for="trip-carry-on"><input id="trip-carry-on" name="carry_on"
 type="checkbox" value="1"{checked}> Carry-on only (pack light)</label>
<div class="actions"><button type="submit">Plan my packing</button></div>
</form>
</section>"""

    @staticmethod
    def _summary_card(trip: SavedTrip) -> str:
        parts = [
            '<section class="card" aria-labelledby="trip-summary">',
            '<h2 id="trip-summary">The trip</h2><div class="strip">',
            f"<p><strong>Where:</strong> {_e(trip.destination)}",
        ]
        if trip.place and trip.place.lower() != trip.destination.lower():
            parts.append(f' <span class="muted">(weather for {_e(trip.place)})</span>')
        parts.append("</p>")
        parts.append(f"<p><strong>When:</strong> {_span(trip)}</p>")
        parts.append(f"<p><strong>Plans:</strong> {_e(trip.plans or 'none given')}</p>")
        parts.append(
            f"<p><strong>Luggage:</strong> {'carry-on only' if trip.carry_on else 'normal'}</p>"
        )
        if trip.style:
            parts.append(f"<p><strong>Style:</strong> {_e(trip.style)}</p>")
        parts.append("</div>")
        basis = BASIS_TEXT.get(trip.basis)
        if basis:
            # Past-years weather from day one means a far trip; later, the forecast had failed.
            if trip.basis == "typical" and trip.weather_on(trip.start.isoformat()):
                basis += BEYOND_FORECAST
            parts.append(f'<p class="muted">{_e(basis)}</p>')
        parts.append("</section>")
        return "".join(parts)

    @staticmethod
    def _pack_card(trip: SavedTrip, items: Mapping[str, Item]) -> str:
        plan = trip.plan
        parts = ['<section class="card" aria-labelledby="pack-list">']
        parts.append(f'<h2 id="pack-list">Pack ({len(plan.pack)})</h2>')
        parts.append(_item_list(plan.pack, items) if plan.pack else "<p>Nothing to pack.</p>")
        parts.append('<h3 id="transit">Wear on the way</h3>')
        if plan.wear_travel:
            parts.append(_item_list(plan.wear_travel, items))
        else:
            parts.append(
                "<p>Wear the first day's outfit, with your bulkiest jacket and shoes, so they "
                "don't take up room in your bag.</p>"
            )
        laundry = [
            i for i in plan.pack + plan.wear_travel if i in items and items[i].status == "laundry"
        ]
        if laundry:
            parts.append(
                f"<p><strong>Wash before you go:</strong> "
                f"{_e(', '.join(_label(i, items) for i in laundry))}</p>"
            )
        parts.append("</section>")
        return "".join(parts)

    @staticmethod
    def _days_card(trip: SavedTrip, items: Mapping[str, Item]) -> str:
        planned = {d.day: d for d in trip.plan.days}
        rows = []
        for day in trip.dates():
            iso = day.isoformat()
            entry = planned.get(iso)
            wx = trip.weather_on(iso)
            parts = [
                f'<li class="day-row"><div><strong>{day_text(day, short=True)}</strong>'
                f'<br><span class="code">{iso}</span>'
            ]
            if wx is not None:
                parts.append(f'<br><span class="muted">{_e(wx.line())}</span>')
            parts.append("</div><div>")
            if entry is not None and entry.items:
                parts.append(thumbs(entry.items, items))
                parts.append(_e(", ".join(_label(i, items) for i in entry.items)))
                if entry.note:
                    parts.append(f"<br><em>{_e(entry.note)}</em>")
            else:
                parts.append("No outfit planned for this day.")
            parts.append("</div></li>")
            rows.append("".join(parts))
        return (
            '<section class="card" aria-labelledby="daily">'
            '<h2 id="daily">Day by day</h2>'
            f'<ul class="key-list">{"".join(rows)}</ul></section>'
        )

    @staticmethod
    def _gaps_card(trip: SavedTrip) -> str:
        plan = trip.plan
        if plan.missing:
            gaps = "".join(f"<li>{_e(m)}</li>" for m in plan.missing)
            body = f"<ul>{gaps}</ul>"
        elif plan.source == "rules":
            body = "<p>The offline rules can't check your plans for gaps.</p>"
        else:
            body = "<p>Your closet covers this trip.</p>"
        tips = ""
        if plan.tips:
            tips = "<h3>Tips</h3><ul>" + "".join(f"<li>{_e(t)}</li>" for t in plan.tips) + "</ul>"
        source = _source_text(plan.source)
        source_line = f'<p class="muted">{_e(source)}</p>' if source else ""
        return (
            '<section class="card" aria-labelledby="gaps">'
            '<h2 id="gaps">Not in your closet</h2>'
            f"{body}{tips}{source_line}{_notes(trip.notes)}</section>"
        )

    def _delete_form(self, token: str, trip: SavedTrip) -> str:
        return (
            '<details class="card"><summary><h2>Delete this trip</h2><span class="muted">'
            "Removes the packing list for good.</span></summary>"
            '<div class="fold">'
            f'<form method="post" action="/trips/{_e(trip.ref)}/delete">'
            f"{self._csrf(token)}"
            '<button type="submit" class="danger">Delete this trip</button></form>'
            "</div></details>"
        )

    @staticmethod
    def _trip_rows(trips: Sequence[SavedTrip]) -> str:
        if not trips:
            return '<p class="empty">No trips yet.</p>'
        rows = []
        for t in trips:
            rows.append(
                f'<li class="item-row"><div><a href="/trips/{_e(t.ref)}">'
                f"{_e(t.destination)}</a><br>"
                f'<span class="muted">{_span(t)} · {len(t.plan.pack)} to pack</span>'
                "</div></li>"
            )
        return f'<ul class="item-list">{"".join(rows)}</ul>'

    @staticmethod
    def _page_num(request: Request) -> int:
        raw = request.query_params.get("page", "")
        try:
            return max(1, int(raw))
        except ValueError:
            return 1

    @staticmethod
    def _pagination(page: int, total_pages: int) -> str:
        if total_pages <= 1:
            return ""
        parts = ['<nav class="pagination" aria-label="Trips pages">']
        if page > 1:
            prev_href = "/trips" if page == 2 else f"/trips?page={page - 1}"
            parts.append(f'<a href="{prev_href}">Newer</a> ')
        parts.append(f'<span class="muted">Page {page} of {total_pages}</span>')
        if page < total_pages:
            parts.append(f' <a href="/trips?page={page + 1}">Older</a>')
        parts.append("</nav>")
        return "".join(parts)

    async def _render_index(
        self,
        request: Request,
        trips: UserTrips,
        values: Mapping[str, str] | None = None,
        error: TripInputError | None = None,
        status_code: int = 200,
    ) -> Response:
        token = self._token(request)
        context = await run_in_threadpool(trips.context)
        values = values or {"style": context.style}
        total = await run_in_threadpool(trips.trip_count)
        total_pages = max(1, (total + MAX_TRIPS - 1) // MAX_TRIPS)
        page = min(self._page_num(request), total_pages)
        offset = (page - 1) * MAX_TRIPS
        saved = await run_in_threadpool(trips.trips, MAX_TRIPS, offset)
        error_card = _error_card(error.message) if error and not error.field else ""
        body = f"""<h1>Trips</h1>
{_notice(request)}{error_card}
{self._form(token, values, error, context.today())}
<section class="card" aria-labelledby="saved-trips">
<h2 id="saved-trips">Your trips</h2>
{self._trip_rows(saved)}
{self._pagination(page, total_pages)}
</section>"""
        return self.pages.render(request, "Trips", body, token, status_code)

    def _render_trip(self, request: Request, trip: SavedTrip, items: Mapping[str, Item]):
        token = self._token(request)
        body = "".join(
            [
                '<a class="crumb" href="/trips">All trips</a>',
                f"<h1>{_e(_title(trip))}</h1>",
                self._summary_card(trip),
                self._pack_card(trip, items),
                self._days_card(trip, items),
                self._gaps_card(trip),
                self._delete_form(token, trip),
            ]
        )
        return self.pages.render(request, _title(trip), body, token)

    # ---- routes ------------------------------------------------------------------------------

    async def index(self, request: Request) -> Response:
        trips = self._user(request)
        if trips is None or self._other_user(request):
            return forbidden()
        return await self._render_index(request, trips)

    async def alias(self, request: Request) -> Response:
        if self._user(request) is None or self._other_user(request):
            return forbidden()
        return self._redirect("/trips")

    async def create(self, request: Request) -> Response:
        trips = self._user(request)
        if trips is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
            raw = {key: str(form.get(key) or "") for key in FORM_FIELDS}
        finally:
            await form.close()
        try:
            trip = await run_in_threadpool(trips.plan, raw)
        except TripInputError as e:
            return await self._render_index(request, trips, raw, e, e.status)
        return self._redirect(f"/trips/{trip.ref}")

    async def show(self, request: Request) -> Response:
        trips = self._user(request)
        if trips is None or self._other_user(request):
            return forbidden()
        try:
            trip = await run_in_threadpool(trips.trip, request.path_params["ref"])
        except TripNotFoundError:
            return not_found()
        items = await run_in_threadpool(trips.items_by_id)
        return self._render_trip(request, trip, items)

    async def delete(self, request: Request) -> Response:
        trips = self._user(request)
        if trips is None:
            return forbidden()
        form = await request.form()
        try:
            if self._other_user(request, form):
                return forbidden()
        finally:
            await form.close()
        try:
            await run_in_threadpool(trips.delete, request.path_params["ref"])
        except TripNotFoundError:
            return not_found()
        return self._redirect("/trips?notice=deleted")

    def routes(self) -> list[Route]:
        return [
            Route("/trips", self.index, methods=["GET"]),
            Route("/trips", self.create, methods=["POST"]),
            Route("/pack", self.alias, methods=["GET"]),
            Route("/trips/{ref}", self.show, methods=["GET"]),
            Route("/trips/{ref}/delete", self.delete, methods=["POST"]),
        ]

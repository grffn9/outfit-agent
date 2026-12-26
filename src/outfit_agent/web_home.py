"""The home page for `outfit web`: today's outfit, what is left to set up, the closet in numbers
and the next trip. It only reads what is already saved: it never makes a pick or calls a model."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from .csrf import FIELD as CSRF_FIELD
from .items import Item
from .theme import day_text, item_tiles
from .web import Pages, _e, forbidden, identity_of
from .web_calendars import Calendars
from .web_outfits import OutfitEntry, Outfits
from .web_store import UserContext
from .web_trips import SavedTrip, Trips


@dataclass(frozen=True)
class Overview:
    entry: OutfitEntry | None
    items: dict[str, Item]
    worn: int
    trip: SavedTrip | None  # the next one that isn't over
    has_calendar: bool
    has_ai: bool


def _greeting(hour: int) -> str:
    if 4 <= hour < 12:
        return "Good morning"
    return "Good afternoon" if 12 <= hour < 18 else "Good evening"


class HomePage:
    def __init__(self, pages: Pages, outfits: Outfits, trips: Trips, calendars: Calendars):
        self.pages = pages
        self.outfits = outfits
        self.trips = trips
        self.calendars = calendars

    def _overview(self, request: Request, today: date) -> Overview:
        identity = identity_of(request)
        store = self.pages.storage.for_user(identity)
        outfits = self.outfits.for_user(identity)
        coming = [t for t in self.trips.for_user(identity).trips(limit=None) if t.end >= today]
        return Overview(
            entry=outfits.for_day(today),
            items=outfits.items_by_id(),
            worn=outfits.history_page(1, 1).totals["worn"],
            trip=min(coming, key=lambda t: t.start, default=None),
            has_calendar=bool(self.calendars.for_user(store).sources()),
            # A profile or the shared AI may already cover them; asking either here would make the
            # home page wait on the network, so having one set up is enough not to ask for a key.
            has_ai=bool(
                store.has_keys() or store.profile or os.environ.get("SHARED_AI_URL", "").strip()
            ),
        )

    @staticmethod
    def _outfit(entry: OutfitEntry | None, items: dict[str, Item], can_pick: bool) -> str:
        skipped = entry is not None and entry.status == "skipped"
        if entry is None or skipped or not entry.outfit.items:
            title = "You skipped today" if skipped else "No outfit picked yet"
            text = (
                "Changed your mind? Open today to undo the skip or pick another outfit."
                if skipped and entry.outfit.items  # a skipped pick keeps its items
                else "Changed your mind? Open today to pick an outfit."
                if skipped
                else "Get one from your closet, matched to the weather and your day."
                if can_pick
                else "Add a few clothes and your first outfit is one tap away."
            )
            link = (
                '<a class="btn" href="/today">Open today\'s outfit</a>'
                if can_pick or skipped
                else '<a class="btn" href="/closet/add">Add clothes</a>'
            )
            return (
                '<section class="card look" aria-labelledby="outfit"><div>'
                f'<h2 id="outfit">{title}</h2><p>{text}</p>'
                f'<p class="actions">{link}</p></div></section>'
            )
        weather = (
            f'<p class="weather"><strong>Weather</strong> {_e(entry.weather)}</p>'
            if entry.weather
            else ""
        )
        return (
            '<section class="card look" aria-labelledby="outfit"><div>'
            f'<h2 id="outfit">{_e(entry.outfit.summary or "Your outfit")}</h2>{weather}'
            '<p class="actions"><a class="btn" href="/today">See today\'s outfit</a></p></div>'
            f'<div class="look-items">{item_tiles(entry.outfit.items, items)}</div></section>'
        )

    @staticmethod
    def _setup(context: UserContext, seen: Overview) -> str:
        steps = (
            (
                bool(context.preferences.location),
                "Set your location",
                "So picks know the weather, and are ready each morning.",
                "/settings",
                "Open settings",
            ),
            (
                bool(seen.items),
                "Add your clothes",
                "By hand, or from a photo of the item or its tag.",
                "/closet/add",
                "Add an item",
            ),
            (
                seen.has_calendar,
                "Connect a calendar",
                "Optional. A dinner or a gym class changes what to wear.",
                "/calendars",
                "Add a calendar",
            ),
            (
                seen.has_ai,
                "Add an AI key",
                "Optional. Without one, offline rules pick your outfits.",
                "/keys",
                "Add a key",
            ),
        )
        left = [s for s in steps if not s[0]]
        if not left:
            return ""
        rows = "".join(
            f"<li><div><strong>{title}</strong>"
            f'<p class="muted">{text}</p></div>'
            f'<a class="btn secondary" href="{href}">{label}</a></li>'
            for _, title, text, href, label in left
        )
        done = len(steps) - len(left)
        return (
            '<section class="card" aria-labelledby="setup"><div class="card-head">'
            '<h2 id="setup">Finish setting up</h2>'
            f'<p class="muted">{done} of {len(steps)} done</p></div>'
            f'<ul class="steps">{rows}</ul></section>'
        )

    @staticmethod
    def _stats(seen: Overview) -> str:
        statuses = [it.status for it in seen.items.values()]
        numbers = (
            ("Items in your closet", len(statuses) - statuses.count("retired")),
            ("Ready to wear", statuses.count("available")),
            ("In the laundry", statuses.count("laundry")),
            ("Outfits worn", seen.worn),
        )
        cells = "".join(f"<div><dt>{name}</dt><dd>{n}</dd></div>" for name, n in numbers)
        return f'<dl class="stats">{cells}</dl>'

    @staticmethod
    def _trip(trip: SavedTrip | None, today: date) -> str:
        if trip is None:
            return """<section class="card" aria-labelledby="trips">
<h2 id="trips">Trips</h2>
<p class="muted">A packing list and an outfit for each day, matched to the forecast.</p>
<p class="actions"><a class="btn secondary" href="/trips">Plan a trip</a></p>
</section>"""
        days = (trip.start - today).days
        when = "Under way" if days <= 0 else "Tomorrow" if days == 1 else f"In {days} days"
        return f"""<section class="card" aria-labelledby="trips">
<h2 id="trips">{_e(trip.place or trip.destination)}</h2>
<p class="muted">{when} · {len(trip.plan.pack)} to pack</p>
<p class="actions"><a class="btn secondary" href="/trips/{_e(trip.ref)}">Open packing list</a></p>
</section>"""

    async def home(self, request: Request) -> Response:
        identity = identity_of(request)
        if not identity.is_user:
            return forbidden()
        token = self.pages.tokens.issue(identity)
        context = await self.pages.user_context(request)
        now = context.now()
        today = now.date()
        seen = await run_in_threadpool(self._overview, request, today)
        can_pick = any(it.status == "available" for it in seen.items.values())
        body = f"""<div class="page-head"><div>
<h1>{_greeting(now.hour)}</h1>
<p>{day_text(today)}</p>
</div></div>
{self._outfit(seen.entry, seen.items, can_pick)}
{self._stats(seen)}
{self._setup(context, seen)}
<div class="tiles">
{self._trip(seen.trip, today)}
<section class="card" aria-labelledby="shopping">
<h2 id="shopping">Shopping</h2>
<p class="muted">Set a budget, see what your closet is missing and get a verdict on what you
find.</p>
<p class="actions"><a class="btn secondary" href="/shop">Go shopping</a></p>
</section>
<section class="card" aria-labelledby="closet">
<h2 id="closet">Closet</h2>
<p class="muted">Keep it current: add new things, and mark what's in the laundry or away.</p>
<p class="actions"><a class="btn secondary" href="/closet">Open your closet</a></p>
</section>
</div>
<section class="card" aria-labelledby="account">
<div class="card-head"><h2 id="account">Your account</h2>
<p class="muted">Signed in as <span class="email">{_e(identity.email)}</span></p></div>
<div>
{self.pages._context_summary(context)}
<div class="actions"><a class="btn secondary" href="/settings">Edit settings</a>
<form method="post" action="/signout">
<input type="hidden" name="{CSRF_FIELD}" value="{_e(token)}">
<button type="submit" class="secondary">Sign out of this browser</button>
</form></div>
</div>
</section>
"""
        return self.pages.render(request, "Home", body, token)

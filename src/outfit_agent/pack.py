"""Trip packing: what to bring from your closet for a destination, dates and plans."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from .db import Outfit
from .events import Event
from .items import Item
from .llm import Chain, LLMError
from .recommend import (
    STYLE_RULE,
    Context,
    SuggestionError,
    _ids,
    _texts,
    item_lines,
    rules_outfit,
)
from .weather import DayWeather, unit_note

# A late event's tail this short doesn't count for the next day; `events.parse_events` drops it too.
LATE_TAIL = timedelta(hours=6)


@dataclass
class TripDay:
    day: str
    items: list[str]
    note: str = ""


@dataclass
class TripPlan:
    destination: str
    start: date
    end: date
    pack: list[str]
    wear_travel: list[str] = field(default_factory=list)
    days: list[TripDay] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    tips: list[str] = field(default_factory=list)
    source: str = ""
    warnings: list[str] = field(default_factory=list)
    style: str = ""


@dataclass
class Trip:
    destination: str
    start: date
    end: date
    plans: str = ""
    carry_on: bool = False
    weather: list[DayWeather] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    profile: str = ""
    style: str = ""

    def dates(self) -> list[date]:
        return [self.start + timedelta(days=i) for i in range((self.end - self.start).days + 1)]

    def events_on(self, day: date) -> list[Event]:
        out = []
        for e in self.events:
            start = e.start.date() if isinstance(e.start, datetime) else e.start
            if e.all_day and e.end is not None and not isinstance(e.end, datetime):
                if start <= day < e.end:  # an all-day event's end date is exclusive
                    out.append(e)
            elif start == day:
                out.append(e)
            elif start < day and not e.all_day and isinstance(e.end, datetime):
                # The end is in the user's timezone already, so its clock time is what counts.
                if e.end.replace(tzinfo=None) - datetime.combine(day, time()) > LATE_TAIL:
                    out.append(e)
        return out


def _event_line(event: Event) -> str:
    """The event for the prompt, with its dates when its clock times span several days."""
    if isinstance(event.start, datetime) and isinstance(event.end, datetime):
        first, last = event.start.date(), event.end.date()
        if first != last:
            return f"{event.line()} (runs {first.isoformat()} to {last.isoformat()})"
    return event.line()


ANSWER_SHAPE = (
    '{"pack": ["TOP-001"], "wear_travel": ["OUT-001", "SHO-001"], "days": [{"date": '
    '"YYYY-MM-DD", "items": ["TOP-001"], "note": "short"}], "missing": ["swimsuit: none in '
    'the closet"], "tips": ["short tip"]}'
)


def trip_prompt(trip: Trip, items: list[Item], history: list[Outfit]) -> str:
    weather = {w.day: w for w in trip.weather}
    lines = []
    for d in trip.dates():
        w = weather.get(d.isoformat())
        events = "; ".join(_event_line(e) for e in trip.events_on(d))
        lines.append(
            f"- {d.strftime('%a %Y-%m-%d')}: {w.line() if w else 'weather unknown'}"
            + (f" | calendar: {events}" if events else "")
        )
    bag = (
        "Carry-on only: pack light, mix and match, and re-wear tops where reasonable."
        if trip.carry_on
        else "Normal luggage."
    )
    about = f"\nAbout the user: {trip.profile}" if trip.profile else ""
    if trip.style:
        about += f"\nIntended style: {trip.style}"
    style_rule = f"\n{STYLE_RULE}" if trip.style else ""
    span = f"{trip.start.isoformat()} to {trip.end.isoformat()} ({len(trip.dates())} days)"
    units = f"{unit_note(trip.weather[0].units)}\n" if trip.weather else ""
    return f"""You are a practical personal stylist packing the user's trip from their own closet.

Trip: {trip.destination}, {span}
Plans: {trip.plans or "not given"}
{bag}{about}

Day by day:
{units}{chr(10).join(lines)}

Closet (id | category | name | details | last worn | notes; items marked laundry must be
washed before leaving):
{item_lines(items, trip.start, history)}

Rules:
- Use only IDs from the closet list. Plan one outfit per trip day.
- Pack the fewest items that cover every day: re-wear bottoms, shoes, layers and outerwear;
  a fresh top for most days.
- Cover the coldest and wettest day, and every plan (formal events, hiking, swimming...). If
  the closet has nothing for a plan, list it in "missing".
- Put the bulkiest pieces in "wear_travel" (worn on the travel day, not packed).
- Every ID in "days" must be in "pack" or "wear_travel".{style_rule}

Reply with ONLY a JSON object: {ANSWER_SHAPE}"""


def check_plan(answer: object, trip: Trip, allowed: dict[str, Item]) -> TripPlan:
    if not isinstance(answer, dict):
        raise SuggestionError("answer is not a JSON object")
    pack, travel = _ids(answer.get("pack")), _ids(answer.get("wear_travel"))
    answer_days = answer.get("days")
    if answer_days is not None and not isinstance(answer_days, list):
        raise SuggestionError('"days" is not a list')
    days = []
    trip_days = {d.isoformat() for d in trip.dates()}
    for d in answer_days or []:
        if not isinstance(d, dict) or str(d.get("date")) not in trip_days:
            continue
        days.append(TripDay(str(d["date"]), _ids(d.get("items")), str(d.get("note") or "")))
    used = [i for day in days for i in day.items]
    unknown = sorted({i for i in pack + travel + used if i not in allowed})
    if unknown:
        raise SuggestionError(f"these IDs are not in the closet list: {', '.join(unknown)}")
    if not pack and not travel:
        raise SuggestionError("nothing to pack")
    # An item worn on a trip day but left off both lists still has to come along.
    pack += [i for i in dict.fromkeys(used) if i not in pack and i not in travel]
    return TripPlan(
        destination=trip.destination,
        start=trip.start,
        end=trip.end,
        pack=[i for i in pack if i not in travel],
        wear_travel=travel,
        days=sorted(days, key=lambda d: d.day),
        missing=_texts(answer.get("missing")),
        tips=_texts(answer.get("tips")),
        style=trip.style,
    )


def plan_trip(
    trip: Trip, items: list[Item], history: list[Outfit], chain: Chain | None
) -> TripPlan:
    if not items:
        raise SuggestionError("no items to pack; add some with `outfit add`")
    allowed = {it.id: it for it in items}
    warnings: list[str] = []
    if chain is not None:
        prompt = trip_prompt(trip, items, history)
        for attempt in range(2):
            try:
                plan = check_plan(chain.ask_json(prompt), trip, allowed)
                plan.source = chain.last_backend
                plan.warnings = warnings
                return plan
            except SuggestionError as e:
                warnings.append(f"model answer rejected: {e}")
                if attempt == 0:
                    prompt += f"\n\nYour previous answer was invalid ({e}). Answer again."
            except LLMError as e:
                warnings.append(str(e))
                break
    plan = rules_plan(trip, items, history)
    plan.warnings = warnings + plan.warnings
    return plan


def rules_plan(trip: Trip, items: list[Item], history: list[Outfit]) -> TripPlan:
    """One rules outfit per day, re-wearing anything but tops where it fits."""
    weather = {w.day: w for w in trip.weather}
    packed: set[str] = set()
    order: list[str] = []
    days: list[TripDay] = []
    past = list(history)
    tips = ["Wear your bulkiest jacket and shoes on the travel day."]
    warnings: list[str] = []
    for d in trip.dates():
        ctx = Context(
            day=d,
            place=trip.destination,
            weather=weather.get(d.isoformat()),
            events=trip.events_on(d),
            profile=trip.profile,
            style=trip.style,
        )
        pick = rules_outfit(ctx, items, past, packed=packed)
        warnings += [w for w in pick.warnings if w not in warnings]
        note = pick.summary + (f"; bring {', '.join(pick.bring)}" if pick.bring else "")
        days.append(TripDay(d.isoformat(), pick.items, note))
        for i in pick.items:
            if i not in packed:
                packed.add(i)
                order.append(i)
        # Change-of-clothes items come along but don't earn the re-wear bonus.
        order += [i for i in pick.bring if i not in order]
        tips += [f"{d:%a}: {t}" for t in pick.tips if "workout" in t]
        past.insert(0, Outfit(day=d.isoformat(), items=pick.items))
    if trip.plans:
        warnings.append(
            f"the offline rules can't read your plans ('{trip.plans}'): check they're covered"
        )
    return TripPlan(
        trip.destination,
        trip.start,
        trip.end,
        pack=order,
        days=days,
        tips=tips,
        source="rules",
        warnings=warnings,
        style=trip.style,
    )

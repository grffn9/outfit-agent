"""Plain-text (Markdown-friendly) output for outfits, trip plans and items."""

from __future__ import annotations

from datetime import date

from .items import Item, describe
from .pack import TripPlan
from .recommend import Context, Suggestion
from .shop import USD, Currency, ShopPlan, Verdict, money
from .weather import DayWeather


def _item_line(item_id: str, items: dict[str, Item]) -> str:
    item = items.get(item_id)
    if not item:
        return f"- {item_id} (no longer in the closet)"
    note = f" (note: {item.notes})" if item.notes else ""
    return f"- {item.id} {item.name}{note}"


def outfit(
    sug: Suggestion, items: dict[str, Item], ctx: Context | None = None, day: date | None = None
) -> str:
    day = ctx.day if ctx else day
    lines = [f"# Outfit for {day.strftime('%a %b %d') if day else 'today'}"]
    if ctx:
        where = f"{ctx.place}: " if ctx.place else ""
        if ctx.weather:
            lines.append(f"{where}{ctx.weather.line()}")
        if ctx.events:
            lines.append("Today: " + " · ".join(e.line() for e in ctx.events))
        if ctx.style:
            lines.append(f"Style: {ctx.style}")
    if sug.summary:
        lines += ["", sug.summary]
    lines += ["", "Wear:"] + [_item_line(i, items) for i in sug.items]
    if sug.bring:
        lines += ["", "Bring:"] + [_item_line(i, items) for i in sug.bring]
    if sug.why:
        lines += ["", f"Why: {sug.why}"]
    if sug.tips:
        lines += ["", "Tips:"] + [f"- {t}" for t in sug.tips]
    if sug.source:
        lines += ["", f"Picked by {sug.source}."]
    return "\n".join(lines)


def push_text(sug: Suggestion, items: dict[str, Item], weather: DayWeather | None) -> str:
    """Short notification body: no calendar details (ntfy topics are readable by anyone
    who knows the name). Tips can quote event titles and times, so they are left out, and
    umbrella advice is worked out from the weather alone."""
    parts = []
    if weather:
        parts.append(weather.line())
    parts += [f"• {items[i].name} ({i})" if i in items else f"• {i}" for i in sug.items]
    if sug.bring:
        parts.append("Bring: " + ", ".join(items[i].name if i in items else i for i in sug.bring))
    if weather and weather.wet and weather.snow < 0.1:
        carried = [items[i] for i in sug.items + sug.bring if i in items]
        if not any(it.category == "outerwear" and it.waterproof for it in carried):
            parts.append("Take an umbrella.")
    return "\n".join(parts)


def trip(plan: TripPlan, items: dict[str, Item], weather: list[DayWeather]) -> str:
    nights = (plan.end - plan.start).days
    lines = [
        f"# Packing for {plan.destination}",
        f"{plan.start.strftime('%a %b %d')} to {plan.end.strftime('%a %b %d')} "
        f"({nights} night{'s' if nights != 1 else ''})",
    ]
    if plan.style:
        lines.append(f"Style: {plan.style}")
    lines += ["", "Weather:"]
    lines += [f"- {date.fromisoformat(w.day).strftime('%a %b %d')}: {w.line()}" for w in weather]
    lines += ["", f"Pack ({len(plan.pack)}):"] + [_item_line(i, items) for i in plan.pack]
    if plan.wear_travel:
        lines += ["", "Wear on the way:"] + [_item_line(i, items) for i in plan.wear_travel]
    laundry = [
        i for i in plan.pack + plan.wear_travel if i in items and items[i].status == "laundry"
    ]
    if laundry:
        lines += ["", "Wash before you go: " + ", ".join(laundry)]
    if plan.days:
        lines += ["", "Day by day:"]
        for d in plan.days:
            note = f" ({d.note})" if d.note else ""
            lines.append(
                f"- {date.fromisoformat(d.day).strftime('%a %b %d')}: {', '.join(d.items)}{note}"
            )
    if plan.missing:
        lines += ["", "Not in your closet:"] + [f"- {m}" for m in plan.missing]
    if plan.tips:
        lines += ["", "Tips:"] + [f"- {t}" for t in plan.tips]
    if plan.source:
        lines += ["", f"Planned by {plan.source}."]
    return "\n".join(lines)


LINK_NOTES = {
    "ok": "page checked",
    "unchecked": "couldn't confirm this page, so check it before buying",
    "search": "store search",
}


def shopping(plan: ShopPlan) -> str:
    def cash(cents: int) -> str:
        return money(cents, plan.currency)

    where = "in person" if plan.mode == "in-person" else "online"
    lines = [f"# Shopping {where}: {cash(plan.budget)} budget"]
    if plan.mode == "in-person":
        lines += [
            f"Stores: {', '.join(plan.stores)}",
            "Likely finds from what these stores usually carry, not live stock.",
        ]
    for store in dict.fromkeys(p.store for p in plan.picks):
        lines += ["", f"{store}:"]
        for p in (p for p in plan.picks if p.store == store):
            why = f": {p.why}" if p.why else ""
            pairs = f" (goes with {', '.join(p.pairs_with)})" if p.pairs_with else ""
            lines.append(f"- {p.name}, about {cash(p.price)}{why}{pairs}")
            if p.url:
                lines.append(f"  {p.url} ({LINK_NOTES.get(p.link, 'unchecked')})")
    if not plan.picks:
        lines += ["", "Nothing fits this budget at these stores."]
    left = plan.budget - plan.total
    lines += [
        "",
        f"Plan: about {cash(plan.total)} of {cash(plan.budget)}, {cash(left)} left, "
        "before tax and shipping.",
    ]
    if plan.tips:
        lines += ["", "Tips:"] + [f"- {t}" for t in plan.tips]
    if plan.source:
        lines += ["", f"Planned by {plan.source}."]
    return "\n".join(lines)


def shopping_verdict(verdict: Verdict, items: dict[str, Item]) -> str:
    def labels(ids: list[str]) -> str:
        return ", ".join(items[i].label() if i in items else i for i in ids)

    lines = [f"{verdict.verdict.upper()}: {verdict.reason}"]
    if verdict.pairs_with:
        lines.append(f"  Goes with: {labels(verdict.pairs_with)}")
    if verdict.similar:
        lines.append(f"  Similar to: {labels(verdict.similar)}")
    return "\n".join(lines)


def shopping_receipt(budget: int, bought: list[tuple[str, int]], currency: Currency = USD) -> str:
    def cash(cents: int) -> str:
        return money(cents, currency)

    spent = sum(price for _, price in bought)
    lines = ["Bought:"] + [f"- {name}, {cash(price)}" for name, price in bought] if bought else []
    lines.append(f"Spent {cash(spent)} of {cash(budget)}, {cash(budget - spent)} left.")
    return "\n".join(lines)


def item_detail(item: Item) -> str:
    rows = [
        f"{item.id}  {item.name}",
        f"  {describe(item)}",
        f"  status: {item.status}",
    ]
    for label, value in (("pattern", item.pattern), ("care", item.care), ("notes", item.notes)):
        if value:
            rows.append(f"  {label}: {value}")
    if item.photos:
        rows.append(f"  photos: {', '.join(item.photos)}")
    return "\n".join(rows)


def proposal(fields: dict, new_id: str | None) -> str:
    order = (
        "name",
        "category",
        "kind",
        "colors",
        "pattern",
        "material",
        "brand",
        "size",
        "warmth",
        "formality",
        "waterproof",
        "care",
        "notes",
        "status",
    )
    rows = []
    for key in order:
        if key not in fields:
            continue
        value = fields[key]
        if isinstance(value, list):
            value = ", ".join(value)
        if isinstance(value, bool):
            value = "yes" if value else ""
        if key == "category" and new_id:
            value = f"{value} (new ID {new_id})"
        if value not in ("", None):
            rows.append(f"  {key:<11}{value}")
    return "\n".join(rows)

"""`outfit` command line: daily pick, closet intake and edits, what-I-have, trips, shopping,
and `outfit web` for the browser app."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sqlite3
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from . import events, notify, render, schedule, serve, weather, web
from .config import PACKAGE_ROOT, Config, ConfigError, load_config
from .db import Closet, Outfit
from .http import FetchError
from .intake import add_item, propose, update_item
from .items import CATEGORIES, STATUSES, Item, ItemError, clean_fields, describe, parse_assignments
from .llm import ApiBackend, Chain, LLMError, _find_agy, check_images
from .pack import Trip, plan_trip
from .recommend import Context, Suggestion, SuggestionError, clean_style, suggest
from .shop import (
    MODES,
    US_MARKET,
    ShopError,
    ShopRequest,
    custom_market,
    judge_find,
    market_for,
    parse_money,
    parse_stores,
    parse_wants,
    plan_shopping,
    price_in_text,
    without_price,
)


class CLIError(RuntimeError):
    pass


def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def today(cfg: Config) -> date:
    """Today in the user's timezone (OUTFIT_TZ), which matters on a server running UTC."""
    return datetime.now(cfg.tz).date() if cfg.tz else date.today()


def parse_day(text: str | None, current: date | None = None) -> date:
    current = current or date.today()
    if not text or text == "today":
        return current
    if text == "tomorrow":
        return current + timedelta(days=1)
    try:
        return date.fromisoformat(text)
    except ValueError as e:
        raise CLIError(f"dates look like 2026-11-24 (or today/tomorrow), got '{text}'") from e


def make_chain(cfg: Config, no_llm: bool) -> Chain | None:
    return None if no_llm else Chain.parse(cfg.llm, cfg.api_keys)


def resolve_place(cfg: Config, closet: Closet, query: str | None) -> weather.Place:
    query = (query or cfg.zip).strip()
    if not query:
        raise CLIError("set OUTFIT_ZIP in .env (or pass --zip)")
    key = weather.place_key(query, cfg.country)
    cached = closet.cache_get(key)
    if cached:
        return weather.Place(**cached)
    place = weather.geocode(query, cfg.country)
    closet.cache_set(key, place.__dict__)
    return place


def build_context(
    cfg: Config,
    closet: Closet,
    day: date,
    zip_code: str | None,
    occasion: str = "",
    use_calendar: bool = True,
    style: str = "",
) -> Context:
    """Weather and calendar for the day. Either failing only produces a warning."""
    todays = []
    if use_calendar and cfg.calendars:
        todays = events.day_events(cfg.calendars, day, cache=closet, warn=warn, tz=cfg.tz)
    ctx = Context(day=day, events=todays, occasion=occasion, profile=cfg.profile, style=style)
    try:
        place = resolve_place(cfg, closet, zip_code)
        ctx.place = place.name
        raw = weather.fetch_day(place, day)
        start, end = events.active_hours(todays, cfg.day_hours, day)
        ctx.weather = weather.summarize_day(raw, day, start, end, cfg.units, cfg.clock)
        ctx.event_weather = [
            "" if e.all_day else weather.at_time(raw, e.start, cfg.units)  # type: ignore[arg-type]
            for e in todays
        ]
    except (weather.WeatherError, FetchError) as e:
        warn(f"{e}; picking without weather")
    return ctx


def _by_id(closet: Closet) -> dict[str, Item]:
    return {it.id: it for it in closet.items(None)}


def _show_warnings(sug) -> None:
    for w in sug.warnings:
        warn(w)


# ---- daily -------------------------------------------------------------------------------


def _push(cfg: Config, closet: Closet, sug: Suggestion, day: date, wx) -> None:
    if not cfg.ntfy_topic:
        warn("--notify needs OUTFIT_NTFY_TOPIC in .env")
        return
    try:
        body = render.push_text(sug, _by_id(closet), wx)
        notify.send(cfg.ntfy_server, cfg.ntfy_topic, f"Outfit for {day:%a %b %d}", body)
    except FetchError as e:
        warn(f"notification not sent: {e}")


def cmd_today(args, cfg: Config, closet: Closet) -> None:
    day = parse_day(args.date, today(cfg))
    style = clean_style(args.style)
    existing = closet.outfit_for(day)
    if existing and style and not args.new and existing.status == "worn":
        raise CLIError(f"{day}'s outfit is already logged as worn; add --new to replace it")
    if existing and not args.new and not style:  # a new style is a request to pick again
        sug = Suggestion(
            existing.items,
            existing.bring,
            existing.summary,
            existing.why,
            existing.tips,
            existing.source,
        )
        print(render.outfit(sug, _by_id(closet), day=day))
        print("\n(already picked; `outfit today --new` picks again)")
        if args.notify:  # e.g. picked last night with --date tomorrow: still push it now
            _push(cfg, closet, sug, day, None)
        return
    items = closet.items()
    if not items:
        raise CLIError("your closet is empty: add items with `outfit add photo.jpg`")
    ctx = build_context(cfg, closet, day, args.zip, style=style)
    history = closet.history(day)
    sug = suggest(ctx, items, history, make_chain(cfg, args.no_llm))
    _show_warnings(sug)
    if not sug.items:
        raise CLIError("nothing in the closet suits today; check `outfit items`")
    picked = Outfit(
        day=day.isoformat(),
        items=sug.items,
        bring=sug.bring,
        summary=sug.summary,
        why=sug.why,
        tips=sug.tips,
        source=sug.source,
    )
    with closet.transaction():  # a pick can take minutes, long enough to run `outfit wore`
        latest = closet.outfit_for(day)
        if latest and latest.status == "worn" and latest != existing:
            raise CLIError(
                f"{day}'s outfit was logged as worn while this pick was being made, so the pick "
                "wasn't saved; `outfit today --new` replaces it"
            )
        closet.save_outfit(picked)  # commits, so it must come last
    text = render.outfit(sug, _by_id(closet), ctx)
    cfg.outfits_dir.mkdir(parents=True, exist_ok=True)
    (cfg.outfits_dir / f"{day.isoformat()}.md").write_text(text + "\n", encoding="utf-8")
    print(text)
    if args.notify:
        _push(cfg, closet, sug, day, ctx.weather)


def cmd_with(args, cfg: Config, closet: Closet) -> None:
    day = parse_day(args.date, today(cfg))
    style = clean_style(args.style)
    chosen = [closet.resolve(ref) for ref in args.items]
    ctx = build_context(
        cfg,
        closet,
        day,
        args.zip,
        occasion=args.occasion or "",
        use_calendar=not args.no_calendar,
        style=style,
    )
    sug = suggest(ctx, chosen, closet.history(day), make_chain(cfg, args.no_llm), restricted=True)
    _show_warnings(sug)
    print(render.outfit(sug, _by_id(closet), ctx))
    if args.wear and not sug.items:
        raise CLIError("none of those items is needed today, so nothing was saved")
    if args.wear:
        closet.save_outfit(
            Outfit(
                day=day.isoformat(),
                kind="with",
                items=sug.items,
                bring=sug.bring,
                summary=sug.summary,
                why=sug.why,
                tips=sug.tips,
                source=sug.source,
            )
        )
        print(f"\nSaved as the outfit for {day}.")
    else:
        print("\n(not logged; add --wear to make it the day's outfit)")


def cmd_wore(args, cfg: Config, closet: Closet) -> None:
    day = parse_day(args.date, today(cfg))
    if not args.items:
        outfit = closet.set_outfit_status(day, "worn")
        print(f"Marked {day}'s outfit as worn: {', '.join(outfit.items)}")
        return
    chosen = [closet.resolve(ref) for ref in args.items]
    closet.save_outfit(
        Outfit(
            day=day.isoformat(),
            kind="manual",
            items=[i.id for i in chosen],
            summary="Logged by you",
            status="worn",
        )
    )
    print(f"Logged for {day}: " + ", ".join(i.label() for i in chosen))


def cmd_skip(args, cfg: Config, closet: Closet) -> None:
    day = parse_day(args.date, today(cfg))
    closet.set_outfit_status(day, "skipped")
    print(f"{day}'s outfit won't count as worn.")


def cmd_history(args, cfg: Config, closet: Closet) -> None:
    try:
        since = today(cfg) - timedelta(days=args.days)
    except OverflowError as e:
        raise CLIError(f"--days {args.days} is out of range") from e
    items = _by_id(closet)
    rows = closet.conn.execute(
        "SELECT day, status, items, source FROM outfits WHERE kind != 'trip' AND day >= ? "
        "ORDER BY day DESC",
        (since.isoformat(),),
    ).fetchall()
    if not rows:
        print("No outfits logged yet.")
        return
    for r in rows:
        names = ", ".join(
            f"{i} {items[i].name}" if i in items else i for i in json.loads(r["items"])
        )
        weekday = date.fromisoformat(r["day"]).strftime("%a")
        print(f"{r['day']} {weekday}  {r['status']:<8} {names}")


# ---- closet ------------------------------------------------------------------------------


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip().lower()
    except EOFError:
        return ""


def _edit_loop() -> dict:
    """The fields the user typed, checked."""
    edits: dict = {}
    print("Type field=value lines (e.g. size=L or notes=runs large); a blank line when done.")
    while True:
        try:
            line = input("> ").strip()
        except EOFError:
            return edits
        if not line:
            return edits
        try:
            edits.update(clean_fields(parse_assignments([line]), partial=True))
        except ItemError as e:
            print(f"  {e}")


def cmd_add(args, cfg: Config, closet: Closet) -> None:
    images = check_images([Path(p) for p in args.photos])
    overrides = parse_assignments(args.set or [])
    edits = clean_fields(overrides, partial=True)  # catches typos before any model call
    if args.no_llm:
        fields = clean_fields(overrides)
        proposal = None
    else:
        chain = make_chain(cfg, False)
        print(f"Reading {len(images)} photo(s)..." if images else "Reading the description...")
        proposal = propose(images, args.text or "", closet.items(None), chain)  # type: ignore[arg-type]
        fields = proposal.fields | edits
    match = closet.get(proposal.match_id) if proposal and proposal.match_id else None
    while True:
        new_id = None if match else closet.next_id(fields["category"])
        print(f"\nProposed item{f' (from {proposal.source})' if proposal else ''}:")
        print(render.proposal(fields, new_id))
        if proposal and proposal.unsure:
            print(f"  guessed: {', '.join(proposal.unsure)}")
        if proposal and proposal.tag_text:
            lines = [line.strip() for line in proposal.tag_text.splitlines() if line.strip()]
            print(f"  tags read: {' / '.join(lines)[:300]}")
        if match:
            reason = f" ({proposal.match_reason})" if proposal and proposal.match_reason else ""
            print(f"\nThis looks like {match.label()}{reason}.")
            choice = (
                "u"
                if args.yes
                else _ask(f"[u]pdate {match.id}, add as [n]ew, [e]dit, or [c]ancel? ")
            )
        else:
            choice = "a" if args.yes else _ask("[a]dd, [e]dit, or [c]ancel? ")
        if choice in ("e", "edit"):
            typed = _edit_loop()
            fields |= typed
            edits |= typed
            continue
        if choice in ("n", "new") and match:
            match = None
            continue
        if choice in ("u", "update") and match:
            item = update_item(closet, match, fields, images, cfg.photos, edits)
            print(f"Updated {item.label()}.")
            return
        if choice in ("a", "add", "y", "yes") and not match:
            item = add_item(closet, fields, images, cfg.photos)
            print(f"Added {item.label()}.")
            return
        print("Nothing saved.")
        return


def cmd_serve(args, cfg: Config, closet: Closet) -> None:
    https = serve.load_https(cfg.serve_cert, cfg.serve_key)
    tls = None
    if https is not None:
        tls, cert = https
        warning = serve.expiry_warning(cert, datetime.now(UTC))
        if warning:
            print(f"outfit serve: warning: {warning}", file=sys.stderr, flush=True)
    app = serve.App(
        cfg.serve_token,
        lambda: Closet(cfg.db_path),
        lambda: Chain.parse(cfg.llm, cfg.api_keys),
        cfg.photos,
        secure=tls is not None,
    )
    try:
        serve.run(app, args.host or serve.lan_address(), args.port, tls)
    finally:
        app.close()


def cmd_items(args, cfg: Config, closet: Closet) -> None:
    statuses = (
        None if args.all else ((args.status,) if args.status else ("available", "laundry", "away"))
    )
    items = [
        it for it in closet.items(statuses) if not args.category or it.category == args.category
    ]
    if not items:
        print("No items." + (" Add one with `outfit add photo.jpg`." if not args.category else ""))
        return
    for it in items:
        status = "" if it.status == "available" else f" [{it.status}]"
        note = f"  note: {it.notes}" if it.notes else ""
        print(f"{it.id}  {it.name}{status}  ({describe(it)}){note}")


def cmd_show(args, cfg: Config, closet: Closet) -> None:
    print(render.item_detail(closet.resolve(args.item)))


def cmd_edit(args, cfg: Config, closet: Closet) -> None:
    item = closet.resolve(args.item)
    item = closet.update(item.id, parse_assignments(args.fields))
    print(render.item_detail(item))


def cmd_note(args, cfg: Config, closet: Closet) -> None:
    item = closet.add_note(closet.resolve(args.item).id, " ".join(args.text))
    print(f"{item.label()}: {item.notes}")


def cmd_status(args, cfg: Config, closet: Closet) -> None:
    ids = [closet.resolve(ref).id for ref in args.items]
    if args.from_status:
        ids += [it.id for it in closet.items((args.from_status,)) if it.id not in ids]
    if not ids:
        raise CLIError("name the items (IDs or names), or use --from laundry")
    closet.set_status(ids, args.status)
    print(f"{len(ids)} item(s) now {args.status}: {', '.join(ids)}")


# ---- trips and setup ---------------------------------------------------------------------


def cmd_pack(args, cfg: Config, closet: Closet) -> None:
    style = clean_style(args.style)
    now = today(cfg)
    start, end = parse_day(args.start, now), parse_day(args.end, now)
    if end < start:
        raise CLIError("--to is before --from")
    if (end - start).days > 30:
        raise CLIError("trips are limited to 31 days")
    place = resolve_place(cfg, closet, args.destination)
    try:
        forecast = weather.trip_weather(place, start, end, now, units=cfg.units)
        missing = weather.missing_days_text(forecast, start, end)
        if missing:
            warn(f"no weather for {missing}; planning those days without it")
    except (weather.WeatherError, FetchError) as e:
        warn(f"{e}; planning without weather")
        forecast = []
    trip_events = []
    if cfg.calendars and not args.no_calendar:
        trip_events = events.load_events(
            cfg.calendars, start, end + timedelta(days=1), cache=closet, warn=warn, tz=cfg.tz
        )
    trip = Trip(
        destination=place.name,
        start=start,
        end=end,
        plans=args.plans or "",
        carry_on=args.carry_on,
        weather=forecast,
        events=trip_events,
        profile=cfg.profile,
        style=style,
    )
    items = closet.items(("available", "laundry"))
    plan = plan_trip(trip, items, closet.history(start), make_chain(cfg, args.no_llm))
    _show_warnings(plan)
    text = render.trip(plan, _by_id(closet), forecast)
    cfg.trips_dir.mkdir(parents=True, exist_ok=True)
    slug = "".join(c if c.isalnum() else "-" for c in place.name.lower()).strip("-")
    path = cfg.trips_dir / f"{start.isoformat()}-{slug}.md"
    path.write_text(text + "\n", encoding="utf-8")
    print(text)
    print(f"\nSaved to {path}")


def _ask_text(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


def _shop_mode(value: str | None) -> str:
    if value:
        return value
    answer = _ask("Shopping [i]n-person or [o]nline? ")
    if answer in ("i", "in-person", "in person", "store"):
        return "in-person"
    if answer in ("o", "online"):
        return "online"
    raise CLIError("choose in-person or online")


def _shop_finds(req: ShopRequest, chain: Chain | None, items: dict[str, Item]) -> list:
    """The in-store loop: judge each find, track what's bought. Ctrl+C ends it and keeps it."""
    bought: list[tuple[str, int]] = []
    remaining = req.budget
    print('\nIn the store, type what you find with its price, like "navy chore coat $68".')
    print("A blank line finishes.")
    try:
        while find := _ask_text("found> "):
            price = price_in_text(find, req.currency)
            while price is None:
                text = _ask_text("Price? (blank to skip this one) ")
                if not text:
                    break
                try:
                    price = parse_money(text, req.currency)
                except ShopError as e:
                    print(f"  {e}")
            if price is None:
                continue
            verdict = judge_find(find, price, remaining, req, chain)
            _show_warnings(verdict)
            print(render.shopping_verdict(verdict, items))
            if price <= remaining and _ask("Buying it? [y/N] ") in ("y", "yes"):
                bought.append((without_price(find, req.currency), price))
                remaining -= price
                print(f"{req.money(remaining)} left of {req.money(req.budget)}.")
    except KeyboardInterrupt:
        print()
    return bought


def _shop_path(cfg: Config, day: date, mode: str) -> Path:
    cfg.shopping_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.shopping_dir / f"{day.isoformat()}-{mode}.md"
    n = 2
    while path.exists():
        path = cfg.shopping_dir / f"{day.isoformat()}-{mode}-{n}.md"
        n += 1
    return path


def _warn_us_defaults(cfg: Config) -> None:
    """Say what comes from the US in a country with no built-in market."""
    if not cfg.shop_stores and not cfg.shop_currency:
        warn(
            f"no store list for {cfg.country} yet; using US stores and US dollars. "
            "Set OUTFIT_STORES and OUTFIT_CURRENCY in .env to use your own"
        )
    elif not cfg.shop_stores:
        warn(
            f"no store list for {cfg.country} yet; using US stores. "
            "Set OUTFIT_STORES in .env to use your own"
        )
    elif not cfg.shop_currency:
        warn(
            f"no currency known for {cfg.country} yet; using US dollars. "
            "Set OUTFIT_CURRENCY in .env to use your own"
        )


def cmd_shop(args, cfg: Config, closet: Closet) -> None:
    mode = _shop_mode(args.mode)
    if mode == "online" and args.stores:
        raise CLIError("--stores is only for in-person shopping; online picks the stores for you")
    if mode == "in-person" and args.suggest is not None:
        raise CLIError("--suggest and --no-suggest are only for online shopping")
    style = clean_style(args.style)
    market = custom_market(cfg.country, cfg.shop_stores, cfg.shop_currency) or US_MARKET
    if market_for(cfg.country) is None:
        _warn_us_defaults(cfg)
    budget = parse_money(
        args.budget or _ask_text("How much do you want to spend? "), market.currency
    )
    wanted = args.want or ""
    suggestions = True
    if mode == "in-person":
        text = args.stores or _ask_text("Which stores? (commas between them) ")
        stores = parse_stores(text, market)
        if not stores:
            raise CLIError("name at least one store")
    else:
        stores = list(market.stores)
        if args.want is None:
            wanted = _ask_text("What kinds of clothes? (blank: what your closet needs) ")
        suggestions = args.suggest
        if suggestions is None:
            suggestions = _ask("Want specific products with links? [Y/n] ") not in ("n", "no")
        if suggestions and args.no_llm:
            warn("direct product links need an LLM; showing store searches instead")
    day = today(cfg)
    req = ShopRequest(
        mode=mode,
        budget=budget,
        items=closet.items(("available", "laundry", "away")),
        day=day,
        stores=stores,
        wants=parse_wants(wanted),
        history=closet.history(day),
        profile=cfg.profile,
        style=style,
        market=market,
    )
    chain = make_chain(cfg, args.no_llm or not suggestions)
    if chain is not None:
        print("Searching store sites..." if mode == "online" else "Thinking about these stores...")
    plan = plan_shopping(req, chain)
    _show_warnings(plan)
    text = render.shopping(plan)
    print(text)
    if mode == "in-person":
        bought = _shop_finds(req, chain, _by_id(closet))
        receipt = render.shopping_receipt(budget, bought, market.currency)
        text += f"\n\n{receipt}"
        print(f"\n{receipt}")
        if bought:
            print('Add what you bought with `outfit add photo.jpg` or `outfit add --text "..."`.')
    path = _shop_path(cfg, day, mode)
    path.write_text(text + "\n", encoding="utf-8")
    print(f"\nSaved to {path}")


def check_phone_page(cfg: Config, now: datetime) -> bool:
    """`outfit check`'s lines for `outfit serve`'s HTTPS setup: paths and expiry date only."""
    try:  # the same checks and messages as `outfit serve`
        https = serve.load_https(cfg.serve_cert, cfg.serve_key)
    except serve.ServeError as e:
        print(f"Phone page: HTTPS, FAILED ({e})")
        return False
    if https is None:
        print("Phone page: plain HTTP (set OUTFIT_SERVE_CERT and OUTFIT_SERVE_KEY for HTTPS)")
        return True
    cert = https[1]
    print(f"Phone page: HTTPS, certificate and key load ({cert.path}, expires {cert.expiry})")
    warning = serve.expiry_warning(cert, now)
    if warning:
        print(f"Phone page: {'FAILED' if cert.expired(now) else 'WARNING'} ({warning})")
    return not cert.expired(now)


def cmd_check(args, cfg: Config, closet: Closet) -> None:
    ok = True
    print(f"Data folder: {cfg.data}")
    print(f"Closet: {len(closet.items(None))} item(s)")
    now = today(cfg)
    tz_name = str(cfg.tz) if cfg.tz else "this computer's (OUTFIT_TZ unset)"
    print(f"Timezone: {tz_name}")
    try:
        place = resolve_place(cfg, closet, None)
        print(f"Location: {cfg.zip} -> {place.name} ({place.lat:.3f}, {place.lon:.3f})")
        w = weather.summarize_day(weather.fetch_day(place, now), now, units=cfg.units)
        print(f"Weather today: {w.line()}")
    except (CLIError, weather.WeatherError, FetchError) as e:
        ok = False
        print(f"Weather: FAILED ({e})")
    if not cfg.calendars:
        print("Calendars: none set (OUTFIT_CALENDARS); every day will look free")
    for n, source in enumerate(cfg.calendars, 1):
        problems: list[str] = []
        found = events.load_events(
            [source], now, now + timedelta(days=7), warn=problems.append, tz=cfg.tz
        )
        if problems:  # load_events reports a failed feed as a warning, not an exception
            ok = False
            print(f"Calendar {n}: FAILED ({problems[0].split(': ', 1)[-1]})")
        else:
            print(f"Calendar {n}: OK, {len(found)} event(s) in the next 7 days")
    finders = {
        "copilot": lambda: shutil.which("copilot"),
        "gemini": _find_agy,
        "claude": lambda: shutil.which("claude"),
    }
    try:
        chain = Chain.parse(cfg.llm, cfg.api_keys)
        for b in chain.backends:
            if isinstance(b, ApiBackend):  # no test call: it would cost money
                print(f"LLM {b.name}: {'key set' if b.key else 'key missing'}")
            else:
                print(f"LLM {b.name}: {'found' if finders[b.name]() else 'NOT FOUND'}")
    except LLMError as e:
        ok = False
        print(f"LLM: {e}")
    print(f"Phone notifications: {'on' if cfg.ntfy_topic else 'off (set OUTFIT_NTFY_TOPIC)'}")
    ok = check_phone_page(cfg, datetime.now(UTC)) and ok
    if not ok:
        raise CLIError("some checks failed")


def cmd_schedule(args, cfg: Config, closet: Closet | None) -> None:
    # uv runs from the repo; a separate OUTFIT_HOME (.env and data/) is passed with --home,
    # as a full path because the job doesn't start in this folder.
    home = cfg.root.absolute() if cfg.root.resolve() != PACKAGE_ROOT.resolve() else None
    try:
        print(schedule.instructions(PACKAGE_ROOT, args.time, home=home, data=cfg.data.absolute()))
    except ValueError as e:
        raise CLIError(str(e)) from e


def cmd_web(args, cfg: Config, closet: Closet | None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        settings = web.load_settings(os.environ, root=cfg.root)
    except web.WebConfigError as e:
        raise CLIError(f"web app not started: {e}") from e
    host = (args.host or os.environ.get("APP_HOST") or web.DEFAULT_HOST).strip()
    port_text = str(args.port or os.environ.get("APP_PORT") or web.DEFAULT_PORT).strip()
    if not port_text.isdigit() or not 0 < int(port_text) < 65536:
        raise CLIError(f"APP_PORT should be a port number, got '{port_text}'")
    web.run(settings, host, int(port_text))


# ---- parser ------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="outfit", description=__doc__)
    p.add_argument(
        "--home", help="folder with .env and data/ (default: OUTFIT_HOME, else this repo)"
    )
    sub = p.add_subparsers(dest="command", required=True)

    def style_opt(sp):
        sp.add_argument("--style", help="the look you're going for, e.g. 'preppy' or 'all black'")

    def day_opts(sp, zip_opt: bool = True):
        sp.add_argument("--date", help="YYYY-MM-DD, today or tomorrow (default: today)")
        if zip_opt:
            sp.add_argument("--zip", help="postal code or place for weather (default: OUTFIT_ZIP)")
        sp.add_argument("--no-llm", action="store_true", help="use the offline rules only")
        style_opt(sp)

    sp = sub.add_parser("today", help="pick today's outfit (the daily run)")
    day_opts(sp)
    sp.add_argument("--new", action="store_true", help="pick again even if today has one")
    sp.add_argument("--notify", action="store_true", help="also push it to your phone (ntfy)")
    sp.set_defaults(func=cmd_today)

    sp = sub.add_parser("with", help="best outfit from only the items you have with you")
    sp.add_argument("items", nargs="+", help="item IDs or name fragments")
    day_opts(sp)
    sp.add_argument("--occasion", help="what it's for, e.g. 'dinner out'")
    sp.add_argument("--no-calendar", action="store_true", help="ignore the calendar")
    sp.add_argument("--wear", action="store_true", help="save it as the day's outfit")
    sp.set_defaults(func=cmd_with)

    sp = sub.add_parser("pack", help="what to bring on a trip")
    sp.add_argument("destination", help="postal code or place, e.g. 'Burlington, VT'")
    sp.add_argument("--from", dest="start", required=True, help="first day, YYYY-MM-DD")
    sp.add_argument("--to", dest="end", required=True, help="last day, YYYY-MM-DD")
    sp.add_argument("--plans", help="e.g. 'wedding Saturday, hiking Sunday'")
    sp.add_argument("--carry-on", action="store_true", help="pack light")
    sp.add_argument("--no-calendar", action="store_true", help="ignore the calendar")
    sp.add_argument("--no-llm", action="store_true", help="use the offline rules only")
    style_opt(sp)
    sp.set_defaults(func=cmd_pack)

    sp = sub.add_parser("shop", help="spend a budget well, in stores or online")
    sp.add_argument("mode", nargs="?", choices=MODES, help="asked if you leave it out")
    sp.add_argument("--budget", help="how much you want to spend, e.g. 200")
    sp.add_argument("--stores", help="in-person: the stores you're going to, comma-separated")
    sp.add_argument("--want", help="kinds of clothes, e.g. 'jeans, rain jacket'")
    sp.add_argument(
        "--suggest",
        action=argparse.BooleanOptionalAction,
        help="online: find specific products with links, or only choose stores",
    )
    sp.add_argument("--no-llm", action="store_true", help="use the offline rules only")
    style_opt(sp)
    sp.set_defaults(func=cmd_shop)

    sp = sub.add_parser("add", help="add an item from photos of it and/or its tags")
    sp.add_argument("photos", nargs="*", help=".jpg/.png/.webp photos of the item or its tags")
    sp.add_argument("--text", help="what you know, e.g. 'black Levi's 511, runs a bit large'")
    sp.add_argument("--set", action="append", metavar="FIELD=VALUE", help="set a field yourself")
    sp.add_argument("--yes", action="store_true", help="accept the proposal without asking")
    sp.add_argument("--no-llm", action="store_true", help="add from --set fields only")
    sp.set_defaults(func=cmd_add)

    sp = sub.add_parser("serve", help="a phone page for adding clothes, on your local network")
    sp.add_argument("--host", help="private address to listen on (default: this computer's)")
    sp.add_argument("--port", type=int, default=8787, help="port (default 8787)")
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("web", help="the browser app, behind Cloudflare Access")
    sp.add_argument(
        "--host", help=f"address to listen on (default: APP_HOST, else {web.DEFAULT_HOST})"
    )
    sp.add_argument("--port", type=int, help=f"port (default: APP_PORT, else {web.DEFAULT_PORT})")
    sp.set_defaults(func=cmd_web, needs_db=False)

    sp = sub.add_parser("items", help="list the closet")
    sp.add_argument("--category", choices=list(CATEGORIES))
    sp.add_argument("--status", choices=list(STATUSES))
    sp.add_argument("--all", action="store_true", help="include retired items")
    sp.set_defaults(func=cmd_items)

    sp = sub.add_parser("show", help="one item in full")
    sp.add_argument("item")
    sp.set_defaults(func=cmd_show)

    sp = sub.add_parser("edit", help="change fields, e.g. outfit edit TOP-001 size=L warmth=3")
    sp.add_argument("item")
    sp.add_argument("fields", nargs="+", metavar="FIELD=VALUE")
    sp.set_defaults(func=cmd_edit)

    sp = sub.add_parser("note", help="add a comment, e.g. outfit note TOP-001 runs large")
    sp.add_argument("item")
    sp.add_argument("text", nargs="+")
    sp.set_defaults(func=cmd_note)

    sp = sub.add_parser("status", help="mark items available, laundry, away or retired")
    sp.add_argument("status", choices=list(STATUSES))
    sp.add_argument("items", nargs="*")
    sp.add_argument(
        "--from",
        dest="from_status",
        choices=list(STATUSES),
        help="every item currently in this status (e.g. --from laundry)",
    )
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("wore", help="confirm today's outfit, or log what you actually wore")
    sp.add_argument("items", nargs="*", help="item IDs or names (omit to confirm the pick)")
    sp.add_argument("--date")
    sp.set_defaults(func=cmd_wore)

    sp = sub.add_parser("skip", help="don't count the day's outfit as worn")
    sp.add_argument("--date")
    sp.set_defaults(func=cmd_skip)

    sp = sub.add_parser("history", help="recent outfits")
    sp.add_argument("--days", type=int, default=14)
    sp.set_defaults(func=cmd_history)

    sp = sub.add_parser("check", help="test the ZIP, calendars and LLM backends")
    sp.set_defaults(func=cmd_check)

    sp = sub.add_parser("schedule", help="print the command that runs `today` every morning")
    sp.add_argument("--time", default="06:30", help="HH:MM, 24-hour (default 06:30)")
    sp.set_defaults(func=cmd_schedule, needs_db=False)
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # type: ignore[union-attr]
    args = build_parser().parse_args(argv)
    if args.home:
        os.environ["OUTFIT_HOME"] = args.home
    closet = None
    try:
        cfg = load_config()
        if getattr(args, "needs_db", True):
            closet = Closet(cfg.db_path)
    except (ConfigError, OSError, sqlite3.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    try:
        args.func(args, cfg, closet)
    except (
        CLIError,
        ItemError,
        LLMError,
        SuggestionError,
        ConfigError,
        weather.WeatherError,
        events.CalendarError,
        FetchError,
        serve.ServeError,
        OSError,
        sqlite3.Error,
    ) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
    finally:
        if closet is not None:
            closet.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

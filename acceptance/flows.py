"""Reusable user-visible UI flows shared across acceptance test suites."""

from __future__ import annotations

from .browser import BrowserSession, HttpResponse, ParsedPage


def add_item_manually(
    session: BrowserSession,
    *,
    name: str,
    category: str,
    warmth: int = 2,
    formality: int = 3,
    colors: str = "navy",
    waterproof: bool = False,
    notes: str = "",
) -> HttpResponse:
    """Navigate to the closet/add UI as a user and submit the manual item form."""
    page = session.open_section(
        "add item",
        "new item",
        "closet",
        "wardrobe",
        fallback_paths=("/closet/add", "/items/add", "/add", "/closet", "/items"),
    )
    add_link = page.find_link("add item", "new item", "manual", "add manually", "add clothing")
    if (
        add_link is not None
        and page.find_form(has_fields=[("name", "title"), ("category",)]) is None
    ):
        page = session.get(add_link.href).page()

    form = page.find_form(
        submit_text=("add", "save", "create"),
        action_hint=("item", "closet", "add"),
        has_fields=[("name", "title"), ("category", "type")],
    )
    assert form is not None, (
        f"Expected a manual closet item form with name and category fields on {page.url}; "
        f"found {len(page.forms)} form(s)."
    )
    fields: dict[str | tuple[str, ...], object] = {
        ("name", "title", "item_name"): name,
        ("category", "type"): category,
        ("warmth",): warmth,
        ("formality",): formality,
        ("colors", "color", "colour"): colors,
        ("waterproof", "rain", "water_resistant"): waterproof,
    }
    if notes:
        fields[("notes", "note")] = notes
    res = session.submit_form(form, fields, button=("add", "save", "create"))
    assert res.status == 200, (
        f"Manual item creation failed with HTTP {res.status}: {res.text[:300]}"
    )
    return res


def seed_basic_wardrobe(session: BrowserSession) -> None:
    """Seed a wearable closet (2 tops, 1 layer, 1 rain shell, 1 bottom, 1 shoe)."""
    pieces = [
        ("Navy Oxford Shirt", "top", 2, 3, "navy", False),
        ("White Poplin Shirt", "top", 2, 3, "white", False),
        ("Charcoal Merino Cardigan", "layer", 3, 3, "charcoal", False),
        ("Olive Waterproof Shell", "outerwear", 3, 2, "olive", True),
        ("Khaki Twill Chinos", "bottom", 2, 3, "khaki", False),
        ("Brown Leather Boots", "shoes", 3, 3, "brown", True),
    ]
    for name, category, warmth, formality, color, waterproof in pieces:
        add_item_manually(
            session,
            name=name,
            category=category,
            warmth=warmth,
            formality=formality,
            colors=color,
            waterproof=waterproof,
        )


def open_keys_page(session: BrowserSession) -> ParsedPage:
    return session.open_section(
        "keys",
        "models",
        "providers",
        "ai",
        "llm",
        fallback_paths=("/settings/keys", "/settings/models", "/keys", "/models", "/settings"),
        via_settings=True,
    )


def add_provider_key(
    session: BrowserSession,
    *,
    provider: str,
    api_key: str,
    model: str = "",
) -> HttpResponse:
    """Add a personal LLM provider API key through the user's settings page."""
    page = open_keys_page(session)
    form = page.find_form(
        submit_text=("add", "save", "connect"),
        action_hint=("key", "provider", "model", "llm"),
        has_fields=[("api_key", "key", "secret", "token")],
    )
    assert form is not None, (
        f"Expected an API-key configuration form on {page.url}; found {len(page.forms)} form(s)."
    )
    fields: dict[str | tuple[str, ...], object] = {
        ("provider", "backend", "vendor", "service"): provider,
        ("api_key", "key", "secret", "token"): api_key,
    }
    if model:
        fields[("model", "model_name", "default_model")] = model
    res = session.submit_form(form, fields, button=("add", "save", "connect"))
    assert res.status == 200, f"Saving provider key failed with HTTP {res.status}: {res.text[:300]}"
    return res


def save_preferences(
    session: BrowserSession,
    *,
    location: str | None = None,
    country: str | None = None,
    units: str | None = None,
    clock: str | None = None,
    timezone: str | None = None,
    morning_time: str | None = None,
    profile: str | None = None,
    style: str | None = None,
    fit: str | None = None,
    warmth_pref: str | int | None = None,
    colors: str | None = None,
) -> HttpResponse:
    """Update user preferences via the settings page."""
    page = session.open_section(
        "settings",
        "preferences",
        "profile",
        fallback_paths=("/settings", "/preferences", "/account"),
    )
    form = page.find_form(
        submit_text=("save", "update"),
        action_hint=("setting", "preference", "profile"),
        has_fields=[("zip", "location", "postal", "city")],
    )
    if form is None:
        form = page.find_form(submit_text=("save", "update"))
    assert form is not None, f"Expected a user preferences form on {page.url}"

    fields: dict[str | tuple[str, ...], object] = {}
    if location is not None:
        fields[("zip", "location", "postal", "city", "home_location")] = location
    if country is not None:
        fields[("country",)] = country
    if units is not None:
        fields[("units", "unit", "temperature_unit")] = units
    if clock is not None:
        fields[("clock", "time_format", "hour_format")] = clock
    if timezone is not None:
        fields[("timezone", "tz", "time_zone")] = timezone
    if morning_time is not None:
        fields[("morning", "pick_time", "morning_time", "daily_time", "schedule_time")] = (
            morning_time
        )
    if profile is not None:
        fields[("profile", "notes", "about", "bio")] = profile
    if style is not None:
        fields[("style", "default_style", "aesthetic")] = style
    if fit is not None:
        fields[("fit", "fit_preference", "fit_notes")] = fit
    if warmth_pref is not None:
        fields[("warmth", "warmth_preference", "temperature_preference", "runs")] = warmth_pref
    if colors is not None:
        fields[("colors", "favorite_colors", "palette", "preferred_colors")] = colors

    res = session.submit_form(form, fields, button=("save", "update"))
    assert res.status == 200, f"Saving preferences failed with HTTP {res.status}: {res.text[:300]}"
    return res

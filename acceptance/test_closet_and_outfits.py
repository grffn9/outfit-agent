"""Acceptance tests for closet management (photos, HEIC, statuses) and daily outfits."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from .browser import BrowserSession
from .conftest import (
    HEIC_BYTES,
    JPEG_BYTES,
    PNG_BYTES,
    WEBP_BYTES,
    RunningWebApp,
    stable_timezone,
)
from .flows import add_item_manually, add_provider_key, save_preferences, seed_basic_wardrobe
from .mock_internet import MockInternetServer


def _find_photo_upload_form(session: BrowserSession):
    page = session.open_section(
        "add item",
        "photo",
        "upload",
        "closet",
        fallback_paths=("/closet/add", "/items/add", "/add", "/closet"),
    )
    form = page.find_form(has_file=True)
    if form is None:
        link = page.find_link("photo", "upload", "add item", "new item")
        if link is not None:
            page = session.get(link.href).page()
            form = page.find_form(has_file=True)
    assert form is not None, f"Expected a photo intake upload form on {page.url}"
    return form


@pytest.mark.parametrize(
    ("filename", "payload", "mime", "edited_name"),
    [
        ("fleece.jpg", JPEG_BYTES, "image/jpeg", "Edited Navy Fleece"),
        ("oxford.png", PNG_BYTES, "image/png", "Edited Crisp PNG Oxford"),
        ("parka.webp", WEBP_BYTES, "image/webp", "Edited Olive WebP Parka"),
    ],
)
def test_photo_intake_supports_jpeg_png_webp_with_review_edit_before_save(
    alice: BrowserSession,
    mock_internet: MockInternetServer,
    filename: str,
    payload: bytes,
    mime: str,
    edited_name: str,
) -> None:
    add_provider_key(alice, provider="openai", api_key="sk-vision-intake-key")
    form = _find_photo_upload_form(alice)

    res = alice.submit_form(
        form,
        files=[(("photo", "photos", "image", "images", "file"), filename, payload, mime)],
    )
    assert res.status == 200
    assert mock_internet.llm_calls and mock_internet.llm_calls[-1].has_images, (
        f"Expected uploaded {mime} photo to be sent to user's vision model"
    )

    # Proposal must be shown for review/editing BEFORE it is saved to the closet!
    proposal_page = res.page()
    closet_now = alice.open_section("closet", "items", fallback_paths=("/closet", "/items"))
    assert edited_name.lower() not in closet_now.text.lower()

    review_form = proposal_page.find_form(
        submit_text=("save", "confirm", "accept", "add"),
        has_fields=[("name", "title")],
    )
    assert review_form is not None, (
        "Photo intake must let the user review and edit proposed fields before saving"
    )

    save_res = alice.submit_form(
        review_form,
        {("name", "title"): edited_name, ("warmth",): 4},
        button=("save", "confirm", "accept", "add"),
    )
    assert save_res.status == 200
    closet_after = alice.open_section("closet", "items", fallback_paths=("/closet", "/items"))
    assert edited_name.lower() in closet_after.text.lower()


def test_photo_proposal_discard_heic_guidance_and_llm_failure_manual_fallback(
    alice: BrowserSession,
    mock_internet: MockInternetServer,
) -> None:
    add_provider_key(alice, provider="openai", api_key="sk-intake-edge-cases")

    # 1. Uploading a photo and NOT confirming (or clicking cancel/discard) does not save item.
    mock_internet.queue_llm(
        {
            "name": "Unsaved Prototype Sweater",
            "category": "layer",
            "warmth": 3,
            "formality": 3,
            "colors": ["grey"],
        }
    )
    up_form = _find_photo_upload_form(alice)
    prop_page = alice.submit_form(
        up_form,
        files=[(("photo", "photos", "image", "file"), "draft.jpg", JPEG_BYTES, "image/jpeg")],
    ).page()
    cancel_form = prop_page.find_form(submit_text=("cancel", "discard"))
    if cancel_form is not None:
        alice.submit_form(cancel_form, button=("cancel", "discard"))
    closet_page = alice.open_section("closet", "items", fallback_paths=("/closet", "/items"))
    assert "unsaved prototype sweater" not in closet_page.text.lower(), (
        "Unconfirmed photo proposal must never be added to the closet"
    )

    # 2. Uploading HEIC returns clear user-facing conversion guidance without a 500 error.
    heic_form = _find_photo_upload_form(alice)
    heic_res = alice.submit_form(
        heic_form,
        files=[(("photo", "photos", "image", "file"), "IMG_1234.HEIC", HEIC_BYTES, "image/heic")],
    )
    assert heic_res.status < 500
    heic_lower = heic_res.text.lower()
    assert "heic" in heic_lower and any(
        fmt in heic_lower for fmt in ("jpeg", "jpg", "png", "webp", "compatible")
    ), f"Expected clear HEIC conversion guidance, got: {heic_res.text[:300]}"

    # 3. When LLM provider fails (503), photo intake falls back cleanly to manual field entry.
    mock_internet.llm_fail = True
    try:
        fallback_form = _find_photo_upload_form(alice)
        fb_res = alice.submit_form(
            fallback_form,
            files=[(("photo", "photos", "image", "file"), "manual.jpg", JPEG_BYTES, "image/jpeg")],
        )
        assert fb_res.status < 500
        fb_page = fb_res.page()
        manual_form = fb_page.find_form(has_fields=[("name", "title"), ("category",)])
        if manual_form is None:
            # May link directly to manual form on the same/next page.
            fb_page = alice.open_section(
                "add item", "closet", fallback_paths=("/closet/add", "/add")
            )
            manual_form = fb_page.find_form(has_fields=[("name", "title"), ("category",)])
        assert manual_form is not None, (
            "When LLM photo proposal fails, user must be able to fill fields manually"
        )
        save_manual = alice.submit_form(
            manual_form,
            {
                ("name", "title"): "Manual Fallback Raincoat",
                ("category",): "outerwear",
                ("warmth",): 3,
                ("formality",): 2,
            },
            button=("save", "add", "create"),
        )
        assert save_manual.status == 200
    finally:
        mock_internet.llm_fail = False


def test_closet_edits_notes_statuses_and_bulk_laundry_reset(
    alice: BrowserSession,
) -> None:
    add_item_manually(alice, name="Chambray Work Shirt", category="top", warmth=2, formality=2)
    add_item_manually(alice, name="Selvedge Denim Jeans", category="bottom", warmth=3, formality=2)

    closet = alice.open_section("closet", "items", fallback_paths=("/closet", "/items"))
    item_link = closet.find_link("chambray work shirt", "top-001")
    detail = alice.get(item_link.href).page() if item_link is not None else closet

    # Edit fields & add a note.
    edit_form = detail.find_form(has_fields=[("warmth",)]) or detail.find_form(
        has_fields=[("size", "brand", "name")]
    )
    if edit_form is None:
        edit_link = detail.find_link("edit")
        if edit_link is not None:
            detail = alice.get(edit_link.href).page()
            edit_form = detail.find_form(has_fields=[("warmth",)]) or detail.find_form(
                has_fields=[("name",)]
            )
    assert edit_form is not None, "Expected an item edit form"
    alice.submit_form(
        edit_form,
        {("size",): "L", ("notes", "note"): "Wash inside out"},
        button=("save", "update"),
    )

    note_form = detail.find_form(
        submit_text=("note", "add note"),
        has_fields=[("note", "notes", "text", "comment")],
    )
    if note_form is not None:
        alice.submit_form(note_form, {("note", "notes", "text", "comment"): "Slightly boxy fit"})

    # Change status across `laundry`, `away`, `retired`, and bulk reset `laundry` -> `available`.
    detail = (
        alice.get(item_link.href).page()
        if item_link is not None
        else alice.open_section("closet", fallback_paths=("/closet", "/items"))
    )
    status_form = detail.find_form(has_fields=[("status",)]) or detail.find_form(
        submit_text=("laundry",)
    )
    assert status_form is not None, (
        "Expected an item status control (available/laundry/away/retired)"
    )
    alice.submit_form(status_form, {("status",): "laundry"}, button=("laundry", "save", "update"))

    closet = alice.open_section("closet", "items", fallback_paths=("/closet", "/items"))
    bulk_reset = closet.find_form(
        submit_text=("laundry", "clean", "wash", "available", "reset"),
        action_hint=("laundry", "status", "reset"),
    )
    assert bulk_reset is not None, (
        "Expected a bulk laundry-to-available reset action on the closet page"
    )
    reset_res = alice.submit_form(
        bulk_reset,
        {("from_status", "from"): "laundry", ("status", "to"): "available"},
        button=("clean", "available", "reset", "wash"),
    )
    assert reset_res.status == 200


def test_morning_auto_pick_on_demand_repick_variety_subset_wore_skip_and_history(
    web_server: RunningWebApp,
    mock_internet: MockInternetServer,
    alice: BrowserSession,
) -> None:
    tz_name = stable_timezone()
    now_local = datetime.now(UTC).astimezone(ZoneInfo(tz_name))
    future_time = f"{min(23, now_local.hour + 2):02d}:30"
    past_time = f"{max(0, now_local.hour - 2):02d}:00"

    seed_basic_wardrobe(alice)

    # 1. When morning time is still in the future today, no outfit has been auto-generated yet.
    save_preferences(alice, location="10001", timezone=tz_name, morning_time=future_time)
    before_page = alice.open_section("today", "outfit", fallback_paths=("/today", "/outfit", "/"))
    assert "navy oxford shirt" not in before_page.text.lower() and (
        "white poplin shirt" not in before_page.text.lower()
    ), "Morning outfit should not auto-generate before the user's configured morning time"

    # 2. Once configured morning time has passed in user's timezone, today's outfit is ready
    #    automatically (and with no API key configured, offline rules produce it with a notice!).
    save_preferences(alice, location="10001", timezone=tz_name, morning_time=past_time)
    auto_page = alice.open_section("today", "outfit", fallback_paths=("/today", "/outfit", "/"))
    auto_lower = auto_page.text.lower()
    assert "navy oxford shirt" in auto_lower or "white poplin shirt" in auto_lower, (
        "Expected today's outfit to be generated automatically once morning pick time has passed"
    )
    assert any(w in auto_lower for w in ("offline", "rule", "no api key", "no model")), (
        "Expected clear notice when offline rules generated the outfit instead of an LLM"
    )

    # 3. Re-pick on demand & confirm wearing today's pick -> appears in history.
    repick_form = auto_page.find_form(
        submit_text=("re-pick", "pick again", "new", "another", "regenerate")
    )
    assert repick_form is not None, "Expected a re-pick / pick-again button on today's outfit page"
    after_repick = alice.submit_form(repick_form).page()
    assert after_repick.status == 200

    wore_form = after_repick.find_form(submit_text=("wore", "confirm", "wear"))
    assert wore_form is not None, "Expected a 'Wore this' / confirm action on today's outfit"
    alice.submit_form(wore_form)

    hist_page = alice.open_section("history", "outfits", fallback_paths=("/history", "/outfits"))
    assert (
        now_local.date().isoformat() in hist_page.text
        or "oxford" in hist_page.text.lower()
        or "poplin" in hist_page.text.lower()
    )

    # 4. Override what was actually worn (`TOP-001`), verify tomorrow's pick rotates to `TOP-002`
    #    for variety, and test subset ('with') outfit picking.
    today_page = alice.open_section("today", "outfit", fallback_paths=("/today", "/outfit", "/"))
    override_form = today_page.find_form(
        submit_text=("actually wore", "override", "log", "update", "wore"),
        has_fields=[("items", "item_ids", "worn")],
    )
    if override_form is not None:
        alice.submit_form(
            override_form,
            {("items", "item_ids", "worn"): ["TOP-001", "BTM-001", "SHO-001"]},
        )

    tomorrow_iso = (now_local.date() + timedelta(days=1)).isoformat()
    tmr_page = alice.open_section("today", "outfit", fallback_paths=("/today", "/outfit", "/"))
    tmr_link = tmr_page.find_link("tomorrow", tomorrow_iso)
    if tmr_link is not None:
        tmr_page = alice.get(tmr_link.href).page()
    tmr_form = tmr_page.find_form(has_fields=[("date", "day")]) or tmr_page.find_form(
        submit_text=("tomorrow", "pick", "generate")
    )
    if tmr_form is not None:
        tmr_page = alice.submit_form(tmr_form, {("date", "day"): tomorrow_iso}).page()
    assert "white poplin shirt" in tmr_page.text.lower(), (
        "Expected tomorrow's outfit pick to rotate away from today's worn top for variety"
    )

    # Pick with only a subset of items currently with the user (`with`).
    with_page = alice.open_section(
        "with",
        "subset",
        "pack light",
        "have with me",
        fallback_paths=("/with", "/outfit/with", "/today"),
    )
    with_form = with_page.find_form(
        submit_text=("pick", "outfit", "with"),
        action_hint=("with", "subset"),
    ) or with_page.find_form(has_fields=[("items", "item_ids", "occasion")])
    assert with_form is not None, "Expected a subset ('with') outfit picker form"
    with_res = alice.submit_form(
        with_form,
        {
            ("items", "item_ids", "subset"): ["TOP-002", "BTM-001", "SHO-001"],
            ("occasion",): "casual coffee",
        },
    )
    assert with_res.status == 200
    assert "white poplin shirt" in with_res.text.lower()
    assert "navy oxford shirt" not in with_res.text.lower()

    # 5. Skip a day so it does not count as worn.
    today_page = alice.open_section("today", "outfit", fallback_paths=("/today", "/outfit", "/"))
    skip_form = today_page.find_form(submit_text=("skip", "didn't wear", "not worn"))
    assert skip_form is not None, "Expected a 'Skip' button/form on the daily outfit page"
    skip_res = alice.submit_form(skip_form, button=("skip",))
    assert skip_res.status == 200

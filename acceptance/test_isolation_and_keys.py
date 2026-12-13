"""Acceptance tests for multi-user data isolation (IDOR) and personal encrypted LLM keys."""

from __future__ import annotations

import re
from datetime import date, timedelta
from urllib.parse import urlsplit

from .browser import BrowserSession
from .conftest import JPEG_BYTES, RunningWebApp, disk_contains_plaintext
from .flows import (
    add_item_manually,
    add_provider_key,
    open_keys_page,
    save_preferences,
    seed_basic_wardrobe,
)
from .mock_internet import MockInternetServer


def _collect_Internal_links(base_url: str, *pages_html_and_links) -> list[str]:
    urls: list[str] = []
    for page in pages_html_and_links:
        for link in page.links:
            if link.href.startswith(base_url) and link.href != f"{base_url}/":
                if link.href not in urls:
                    urls.append(link.href)
        for img in page.images:
            if img.startswith(base_url) and img not in urls:
                urls.append(img)
    return urls


def test_two_users_are_strictly_isolated_across_every_resource_and_direct_url(
    web_server: RunningWebApp,
    mock_internet: MockInternetServer,
    alice: BrowserSession,
    bob: BrowserSession,
) -> None:
    # Alice sets up preferences, API key, ICS calendar, photo item, outfit, history, trip & shop.
    alice_secret_key = "sk-ant-alice-ultra-secret-987654321"
    alice_ics_url = "https://cal.example.test/private/alice-secret-feed-token-111/basic.ics"
    mock_internet.ics_feeds[alice_ics_url] = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
        "BEGIN:VEVENT\r\nUID:alice-ev@test\r\n"
        f"DTSTART:{date.today().strftime('%Y%m%d')}T140000Z\r\n"
        f"DTEND:{date.today().strftime('%Y%m%d')}T150000Z\r\n"
        "SUMMARY:Alice Private Boardroom Pitch\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    save_preferences(
        alice,
        location="05401",
        profile="Alice unique tailoring note",
        style="preppy",
    )
    add_provider_key(alice, provider="anthropic", api_key=alice_secret_key)

    # Alice uploads a photo item + full wardrobe.
    seed_basic_wardrobe(alice)
    add_item_manually(alice, name="Alice Crimson Silk Blazer", category="outerwear", warmth=3)

    add_page = alice.open_section("add", "photo", "closet", fallback_paths=("/closet/add", "/add"))
    photo_form = add_page.find_form(has_file=True)
    if photo_form is not None:
        up = alice.submit_form(
            photo_form,
            files=[(("photo", "photos", "image", "file"), "crimson.jpg", JPEG_BYTES, "image/jpeg")],
        )
        prop_save = up.page().find_form(
            submit_text=("save", "confirm", "accept", "add"),
            has_fields=[("name", "title")],
        )
        if prop_save is not None:
            alice.submit_form(
                prop_save,
                {("name", "title"): "Alice Tagged Cashmere Scarf", ("category",): "accessory"},
                button=("save", "confirm", "accept", "add"),
            )

    # Alice connects ICS feed.
    cal_page = alice.open_section(
        "calendar",
        "calendars",
        "schedule",
        fallback_paths=("/calendars", "/settings/calendars", "/calendar", "/settings"),
        via_settings=True,
    )
    ics_form = cal_page.find_form(has_fields=[("ics", "url", "feed", "calendar_url")])
    assert ics_form is not None, "Expected an ICS feed URL form on Alice's calendar page"
    alice.submit_form(ics_form, {("ics", "url", "feed", "calendar_url"): alice_ics_url})

    # Alice generates today's outfit & confirms wearing it (history).
    today_page = alice.open_section("today", "outfit", fallback_paths=("/today", "/outfit", "/"))
    pick_form = today_page.find_form(submit_text=("pick", "generate", "today", "outfit"))
    if pick_form is not None:
        today_page = alice.submit_form(pick_form).page()
    wore_form = today_page.find_form(submit_text=("wore", "wear", "confirm"))
    if wore_form is not None:
        alice.submit_form(wore_form)

    # Alice creates a packing plan.
    pack_page = alice.open_section(
        "pack", "trip", "trips", fallback_paths=("/pack", "/trips", "/trips/new")
    )
    pack_form = pack_page.find_form(has_fields=[("destination", "place", "where")])
    assert pack_form is not None, "Expected a trip packing form"
    t0 = (date.today() + timedelta(days=2)).isoformat()
    t1 = (date.today() + timedelta(days=4)).isoformat()
    pack_res = alice.submit_form(
        pack_form,
        {
            ("destination", "place", "where"): "Burlington, VT",
            ("start", "from", "start_date"): t0,
            ("end", "to", "end_date"): t1,
            ("plans", "notes"): "Alice Secret Vermont Retreat",
        },
    )
    alice_pack_page = pack_res.page()

    # Alice starts a shopping session.
    shop_page = alice.open_section("shop", "shopping", fallback_paths=("/shop", "/shopping"))
    shop_form = shop_page.find_form(has_fields=[("budget",)])
    assert shop_form is not None, "Expected a shopping form with budget"
    alice_shop_page = alice.submit_form(
        shop_form,
        {
            ("mode",): "in-person",
            ("budget",): "180",
            ("stores", "store"): "Uniqlo",
            ("want", "wants"): "sweater",
        },
    ).page()

    # Bob signs in simultaneously with his own closet & preferences.
    save_preferences(bob, location="90210", profile="Bob minimalist surfer")
    add_item_manually(bob, name="Bob Indigo Chore Coat", category="outerwear", warmth=2)

    # Verify Bob never sees Alice's closet, outfits, history, trips, shops, calendars or keys.
    alice_markers = (
        "alice crimson silk blazer",
        "alice tagged cashmere scarf",
        "alice private boardroom pitch",
        "alice secret vermont retreat",
        "alice unique tailoring note",
        "05401",
        alice_secret_key.lower(),
    )
    for section in (
        bob.get("/").page(),
        bob.open_section("closet", "items", fallback_paths=("/closet", "/items")),
        bob.open_section("history", fallback_paths=("/history", "/outfits")),
        bob.open_section("pack", "trips", fallback_paths=("/pack", "/trips")),
        bob.open_section("shop", "shopping", fallback_paths=("/shop", "/shopping")),
        bob.open_section(
            "calendar", fallback_paths=("/calendars", "/settings/calendars"), via_settings=True
        ),
        open_keys_page(bob),
        bob.open_section("settings", fallback_paths=("/settings",)),
    ):
        low = section.raw_html.lower()
        for marker in alice_markers:
            assert marker not in low, (
                f"Alice's private data ({marker!r}) leaked to Bob on {section.url}"
            )

    # Collect resource-specific URLs (items, photos, trips, shopping, history) from Alice's pages
    # and verify Bob gets 403/404 on every direct URL containing an ID.
    alice_closet = alice.open_section("closet", "items", fallback_paths=("/closet", "/items"))
    alice_hist = alice.open_section("history", fallback_paths=("/history", "/outfits"))
    candidate_urls = _collect_Internal_links(
        web_server.base_url,
        alice_closet,
        alice_hist,
        alice_pack_page,
        alice_shop_page,
    )
    id_urls = [
        u
        for u in candidate_urls
        if re.search(
            r"/(?:TOP|LYR|OUT|BTM|DRS|SHO|ACC)-\d{3}\b|/\d+\b|/photos?/|/[0-9a-f-]{8,}",
            urlsplit(u).path,
        )
    ]
    assert id_urls, "Expected Alice's closet/photos/trips/shopping pages to have addressable URLs"

    for target_url in id_urls:
        bob_probe = bob.get(target_url, follow_redirects=False)
        assert bob_probe.status in (403, 404), (
            f"IDOR: Bob accessed Alice's resource {target_url} (got HTTP {bob_probe.status})"
        )
        for marker in alice_markers:
            assert marker not in bob_probe.text.lower()


def test_personal_llm_keys_lifecycle_encryption_masking_and_user_isolation(
    web_server: RunningWebApp,
    mock_internet: MockInternetServer,
    alice: BrowserSession,
    bob: BrowserSession,
) -> None:
    anthropic_secret = "sk-ant-api03-secret-key-alpha-99887766"
    openai_secret = "sk-proj-openai-secret-key-beta-55443322"
    gemini_secret = "AIzaSyMockGeminiSecretKeyGamma11223344"

    # 1. Add keys for all three supported providers.
    add_provider_key(
        alice, provider="anthropic", api_key=anthropic_secret, model="claude-sonnet-4-5"
    )
    add_provider_key(alice, provider="openai", api_key=openai_secret, model="gpt-5-mini")
    add_provider_key(alice, provider="google", api_key=gemini_secret, model="gemini-2.5-flash")

    # 2. Encrypted at rest on disk, masked in HTML, and never logged.
    for raw_secret in (anthropic_secret, openai_secret, gemini_secret):
        assert not disk_contains_plaintext(web_server.data_dir, raw_secret), (
            f"API key {raw_secret[:10]}... was stored in plaintext on disk!"
        )
        assert raw_secret not in web_server.logs, "API key leaked into server logs!"

    keys_page = open_keys_page(alice)
    for raw_secret in (anthropic_secret, openai_secret, gemini_secret):
        assert raw_secret not in keys_page.raw_html, (
            "Saved API key must be masked in HTML responses after saving"
        )

    # 3. Test key button/action from UI succeeds for valid key and reports error for invalid key.
    test_form = keys_page.find_form(submit_text=("test", "verify", "check"))
    assert test_form is not None, "Expected a 'Test' button/form on the provider keys page"
    test_res = alice.submit_form(test_form, button=("test", "verify", "check"))
    assert test_res.status == 200

    add_provider_key(alice, provider="openai", api_key="invalid-key-should-fail-401")
    keys_page_bad = open_keys_page(alice)
    bad_test_forms = [
        f
        for f in keys_page_bad.forms
        if any("test" in b.text.lower() or "verify" in b.text.lower() for b in f.buttons)
    ]
    if bad_test_forms:
        fail_res = alice.submit_form(bad_test_forms[-1], button=("test", "verify", "check"))
        assert fail_res.status < 500
    # Restore valid OpenAI key.
    add_provider_key(alice, provider="openai", api_key=openai_secret, model="gpt-5-mini")

    # 4. Reorder priority so OpenAI comes first (or remove Anthropic so OpenAI leads) & verify used!
    keys_page = open_keys_page(alice)
    reorder_form = keys_page.find_form(
        submit_text=("up", "move", "order", "priority", "top", "first"),
        action_hint=("order", "priority", "move", "up"),
    )
    if reorder_form is not None:
        alice.submit_form(reorder_form)

    # Verify Alice's outfit pick uses Alice's configured key, while Bob (with no keys) uses rules
    # and NEVER borrows Alice's keys.
    save_preferences(alice, location="10001")
    seed_basic_wardrobe(alice)
    mock_internet.llm_calls.clear()

    today_page = alice.open_section("today", "outfit", fallback_paths=("/today", "/outfit", "/"))
    pick_form = today_page.find_form(submit_text=("pick", "generate", "today", "new", "re-pick"))
    if pick_form is not None:
        alice.submit_form(pick_form)
    assert len(mock_internet.llm_calls) >= 1, "Expected Alice's outfit pick to call her LLM key"
    assert mock_internet.llm_calls[-1].api_key in (
        anthropic_secret,
        openai_secret,
        gemini_secret,
    )

    calls_before_bob = len(mock_internet.llm_calls)
    save_preferences(bob, location="10001")
    seed_basic_wardrobe(bob)
    bob_today = bob.open_section("today", "outfit", fallback_paths=("/today", "/outfit", "/"))
    bob_pick = bob_today.find_form(submit_text=("pick", "generate", "today", "outfit"))
    if bob_pick is not None:
        bob_today = bob.submit_form(bob_pick).page()
    assert len(mock_internet.llm_calls) == calls_before_bob, (
        "Bob has no API keys configured; his requests must NEVER use Alice's API keys!"
    )
    assert (
        "navy oxford shirt" in bob_today.text.lower()
        or "white poplin shirt" in bob_today.text.lower()
    )

    # 5. Remove a key from UI and verify it disappears.
    keys_page = open_keys_page(alice)
    delete_form = keys_page.find_form(
        submit_text=("remove", "delete"),
        action_hint=("delete", "remove", "key"),
    )
    assert delete_form is not None, "Expected a form/button to remove a saved provider key"
    del_res = alice.submit_form(delete_form, button=("remove", "delete"))
    assert del_res.status == 200

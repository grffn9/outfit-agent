"""Acceptance tests for in-person & online shopping assistant and trip packing plans."""

from __future__ import annotations

from datetime import date, timedelta

from .browser import BrowserSession
from .conftest import JPEG_BYTES, stable_timezone
from .flows import add_provider_key, save_preferences, seed_basic_wardrobe
from .mock_internet import MockInternetServer


def test_in_person_shopping_plan_and_text_and_photo_find_verdicts_track_budget(
    alice: BrowserSession,
    mock_internet: MockInternetServer,
) -> None:
    save_preferences(alice, location="10001", timezone=stable_timezone())
    seed_basic_wardrobe(alice)
    add_provider_key(alice, provider="openai", api_key="sk-shop-inperson-key")

    shop_page = alice.open_section("shop", "shopping", fallback_paths=("/shop", "/shopping"))
    start_form = shop_page.find_form(has_fields=[("budget",)])
    assert start_form is not None, "Expected a shopping session form with budget"

    plan_res = alice.submit_form(
        start_form,
        {
            ("mode",): "in-person",
            ("budget",): "200",
            ("stores", "store"): "Uniqlo, J.Crew",
        },
    )
    assert plan_res.status == 200
    session_page = plan_res.page()
    assert "uniqlo" in session_page.text.lower()

    # 1. Judge an in-store find by text + price -> verdict (buy/maybe/skip), pairing, budget update.
    mock_internet.queue_llm(
        {
            "verdict": "buy",
            "reason": "Versatile merino layer that pairs cleanly with your chinos.",
            "pairs_with": ["BTM-001"],
            "similar": [],
        }
    )
    judge_form = session_page.find_form(
        submit_text=("judge", "check", "verdict", "evaluate", "ask"),
        has_fields=[("find", "item", "description", "text", "candidate")],
    ) or session_page.find_form(has_fields=[("find", "item", "description", "candidate")])
    assert judge_form is not None, "Expected an in-store candidate-find form on the shopping page"

    verdict_res = alice.submit_form(
        judge_form,
        {
            ("find", "item", "description", "text", "candidate"): "Uniqlo Lambswool Crewneck $50",
            ("price", "cost", "amount"): "50",
        },
    )
    assert verdict_res.status == 200
    v_page = verdict_res.page()
    v_lower = v_page.text.lower()
    assert "buy" in v_lower
    assert "btm-001" in v_lower or "khaki twill chinos" in v_lower

    # Confirm buying / deduct from remaining budget if separate action, else check remaining $150.
    bought_form = v_page.find_form(submit_text=("bought", "buy", "spend", "take it", "record"))
    if bought_form is not None and bought_form is not judge_form:
        v_page = alice.submit_form(bought_form).page()
    assert "150" in v_page.text, (
        f"Expected remaining $150 ($200 budget - $50 find) on page: {v_page.text[:250]}"
    )

    # 2. Judge a second candidate find from an uploaded store/tag photo (near-duplicate flagged!).
    mock_internet.queue_llm(
        {
            "verdict": "skip",
            "reason": "Very close to the Navy Oxford Shirt you already own.",
            "pairs_with": ["BTM-001"],
            "similar": ["TOP-001"],
        }
    )
    photo_judge_form = v_page.find_form(has_file=True) or judge_form
    photo_verdict = alice.submit_form(
        photo_judge_form,
        {
            ("find", "item", "description", "text", "candidate"): "Blue Oxford Button-Down $45",
            ("price", "cost", "amount"): "45",
        },
        files=[(("photo", "photos", "image", "file"), "find.jpg", JPEG_BYTES, "image/jpeg")],
    )
    assert photo_verdict.status == 200
    pv_lower = photo_verdict.text.lower()
    assert "skip" in pv_lower
    assert "top-001" in pv_lower or "navy oxford shirt" in pv_lower


def test_online_shopping_verifies_allowed_store_domains_and_live_product_links(
    alice: BrowserSession,
    mock_internet: MockInternetServer,
) -> None:
    save_preferences(alice, location="10001", timezone=stable_timezone())
    seed_basic_wardrobe(alice)
    add_provider_key(alice, provider="openai", api_key="sk-shop-online-key")

    # Queue 3 picks:
    # 1) Live product page on allowed store domain -> exact URL kept!
    # 2) Dead 404 product page on allowed domain -> dead URL stripped / replaced with search!
    # 3) Off-domain phishing URL (`evil.example`) -> off-domain URL stripped!
    live_url = "https://www.uniqlo.com/us/en/products/selvedge-slim-jeans"
    dead_url = "https://www.uniqlo.com/us/en/products/discontinued-item"
    evil_url = "https://evil.example/steal-data"
    mock_internet.queue_llm(
        {
            "picks": [
                {
                    "name": "Uniqlo Selvedge Slim Jeans",
                    "category": "bottom",
                    "store": "Uniqlo",
                    "price": 49.90,
                    "why": "Durable dark denim to rotate with chinos.",
                    "pairs_with": ["TOP-001"],
                    "url": live_url,
                },
                {
                    "name": "Uniqlo Vintage Chinos",
                    "category": "bottom",
                    "store": "Uniqlo",
                    "price": 39.90,
                    "why": "Relaxed weekend option.",
                    "pairs_with": ["TOP-002"],
                    "url": dead_url,
                },
                {
                    "name": "Uniqlo Ankle Pants",
                    "category": "bottom",
                    "store": "Uniqlo",
                    "price": 39.90,
                    "why": "Smart office trouser.",
                    "pairs_with": ["TOP-001"],
                    "url": evil_url,
                },
            ],
            "tips": ["Compare rise and inseam measurements."],
        }
    )

    shop_page = alice.open_section("shop", "shopping", fallback_paths=("/shop", "/shopping"))
    online_link = shop_page.find_link("online")
    if online_link is not None:
        shop_page = alice.get(online_link.href).page()
    online_form = shop_page.find_form(
        action_hint=("online", "shop"),
        has_fields=[("budget",)],
    ) or shop_page.find_form(has_fields=[("budget",)])
    assert online_form is not None, "Expected an online shopping form"

    res = alice.submit_form(
        online_form,
        {
            ("mode",): "online",
            ("budget",): "160",
            ("want", "wants", "categories"): "jeans",
            ("style",): "smart casual",
            ("suggest", "find_products", "links"): True,
        },
    )
    assert res.status == 200
    html = res.page().raw_html
    assert live_url in html, "Verified live Uniqlo product link should be shown to the user"
    assert dead_url not in html, "Dead 404 product link must be replaced or omitted"
    assert evil_url not in html, "Off-domain URL must never be rendered in shopping results"


def test_trip_packing_uses_forecast_within_16_days_and_climate_archive_beyond_16_days(
    alice: BrowserSession,
    mock_internet: MockInternetServer,
) -> None:
    save_preferences(alice, location="10001", timezone=stable_timezone())
    seed_basic_wardrobe(alice)
    add_provider_key(alice, provider="openai", api_key="sk-pack-trip-key")

    # Trip 1: near-term trip (within 16-day forecast horizon) with carry-on + wedding plan gap.
    near_start = (date.today() + timedelta(days=3)).isoformat()
    near_end = (date.today() + timedelta(days=5)).isoformat()

    pack_page = alice.open_section(
        "pack", "trip", "trips", fallback_paths=("/pack", "/trips", "/trips/new")
    )
    new_link = pack_page.find_link("new trip", "plan a trip", "pack")
    if new_link is not None and pack_page.find_form(has_fields=[("destination", "place")]) is None:
        pack_page = alice.get(new_link.href).page()
    pack_form = pack_page.find_form(has_fields=[("destination", "place", "where")])
    assert pack_form is not None, "Expected a trip packing form"

    near_res = alice.submit_form(
        pack_form,
        {
            ("destination", "place", "where"): "Burlington, VT",
            ("start", "from", "start_date"): near_start,
            ("end", "to", "end_date"): near_end,
            ("plans", "notes", "activities"): "formal wedding Saturday, brewery tour Sunday",
            ("carry_on", "carryon", "light"): True,
        },
    )
    assert near_res.status == 200
    near_text = near_res.page().text.lower()
    assert "burlington" in near_text
    assert near_start in near_res.page().text
    # Shows travel/transit outfit, packed list, daily outfits, and missing formalwear gap!
    assert "olive waterproof shell" in near_text or "brown leather boots" in near_text
    assert "navy oxford shirt" in near_text
    assert "wedding" in near_text or "formal" in near_text

    # Trip 2: far-future trip (>16 days ahead) -> fetches Open-Meteo archive past-year climate!
    mock_internet.archive_requests.clear()
    far_start = (date.today() + timedelta(days=28)).isoformat()
    far_end = (date.today() + timedelta(days=30)).isoformat()

    pack_page2 = alice.open_section(
        "pack", "trip", "trips", fallback_paths=("/pack", "/trips", "/trips/new")
    )
    pack_form2 = pack_page2.find_form(has_fields=[("destination", "place", "where")])
    if pack_form2 is None:
        link2 = pack_page2.find_link("new trip", "plan", "pack")
        if link2 is not None:
            pack_page2 = alice.get(link2.href).page()
            pack_form2 = pack_page2.find_form(has_fields=[("destination", "place", "where")])
    assert pack_form2 is not None

    far_res = alice.submit_form(
        pack_form2,
        {
            ("destination", "place", "where"): "Boston, MA",
            ("start", "from", "start_date"): far_start,
            ("end", "to", "end_date"): far_end,
            ("plans", "notes", "activities"): "museum walk",
        },
    )
    assert far_res.status == 200
    assert len(mock_internet.archive_requests) >= 1, (
        "Trips beyond 16 days must query Open-Meteo historical archive for typical weather"
    )
    far_lower = far_res.page().text.lower()
    assert "typical" in far_lower or "past years" in far_lower or "boston" in far_lower

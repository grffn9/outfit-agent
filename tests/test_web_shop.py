"""Offline tests for web shopping: in-person sessions with plans and find verdicts tracked
against the budget, online picks with checked product links, per-user isolation and CSRF. Model
calls and link checks go to fakes; nothing touches the network or the user's `data/`."""

from __future__ import annotations

import html
import json
import logging
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from outfit_agent import web
from outfit_agent.access import AccessVerifier, Identity, SigningKeys
from outfit_agent.items import Item
from outfit_agent.secrets_box import SecretBox
from outfit_agent.shop import Pick, ShopPlan, ShopRequest, judge_find, market_for, parse_stores
from outfit_agent.web_ai import BUILTIN_PROVIDERS, ProviderCatalog
from outfit_agent.web_closet import UserCloset
from outfit_agent.web_shop import (
    FAILED_NOTE,
    NO_KEY_NOTE,
    NO_SUGGEST_NOTE,
    Session,
    ShopInputError,
    ShopNotFoundError,
    UserShopping,
    safe_link,
    wear_with,
)
from outfit_agent.web_store import WebStorage
from tests.conftest import FakeChain
from tests.test_web import FakeCerts, Key, as_user, good_env
from tests.test_web_closet import HEIC, JPEG, PNG, WEBP, FakeProviders

ALICE = "alice@example.com"
BOB = "bob@example.com"
ORIGIN = "http://testserver"
SECRET = "web-shop-test-secret-key-at-least-32-characters"
ALICE_KEY = "sk-alice-openai-key-for-shop-tests-123456"

WARDROBE = [
    {"name": "Navy Oxford Shirt", "category": "top", "colors": ["navy"], "formality": 3},
    {"name": "White Poplin Shirt", "category": "top", "colors": ["white"], "formality": 3},
    {"name": "Charcoal Cardigan", "category": "layer", "warmth": 3, "formality": 3},
    {"name": "Khaki Chinos", "category": "bottom", "formality": 3},
    {"name": "Brown Boots", "category": "shoes", "warmth": 3, "formality": 3, "waterproof": True},
]
LIVE = "https://www.uniqlo.com/us/en/products/selvedge-slim-jeans"
DEAD = "https://www.uniqlo.com/us/en/products/discontinued-item"
EVIL = "https://evil.example/steal-data"
IN_PERSON_PLAN = {
    "picks": [
        {
            "name": "Merino Crew Sweater",
            "category": "layer",
            "store": "Uniqlo",
            "price": 49.90,
            "why": "A second warm layer.",
            "pairs_with": ["TOP-001", "BTM-001"],
            "url": "https://www.uniqlo.com/should-not-be-kept-in-person",
        }
    ],
    "tips": ["Feel the knit before you buy."],
}
ONLINE_PLAN = {
    "picks": [
        {
            "name": "Uniqlo Selvedge Slim Jeans",
            "category": "bottom",
            "store": "Uniqlo",
            "price": 49.90,
            "why": "Dark denim to rotate with chinos.",
            "pairs_with": ["TOP-001"],
            "url": LIVE,
        },
        {
            "name": "Uniqlo Vintage Chinos",
            "category": "bottom",
            "store": "Uniqlo",
            "price": 39.90,
            "why": "Relaxed weekend option.",
            "pairs_with": ["TOP-002"],
            "url": DEAD,
        },
        {
            "name": "Uniqlo Ankle Pants",
            "category": "bottom",
            "store": "Uniqlo",
            "price": 39.90,
            "why": "Smart office trouser.",
            "pairs_with": ["TOP-001"],
            "url": EVIL,
        },
    ],
    "tips": ["Compare rise and inseam."],
}
BUY = {
    "verdict": "buy",
    "reason": "Versatile layer for your chinos.",
    "pairs_with": ["BTM-001"],
    "similar": [],
}
SKIP = {
    "verdict": "skip",
    "reason": "Very close to a shirt you own.",
    "pairs_with": ["BTM-001"],
    "similar": ["TOP-001"],
}


class FakeLinks:
    """Stands in for `links.check_link`: live and dead pages by URL, records every check."""

    def __init__(self):
        self.checked: list[tuple[str, str, str]] = []

    def __call__(self, url: str, domain: str, name: str) -> str:
        self.checked.append((url, domain, name))
        if url == LIVE:
            return "ok"
        if url == DEAD:
            return "dead"
        return "unchecked"


@pytest.fixture(scope="module")
def rsa_key() -> Key:
    return Key("shop-k1")


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "web-data"


@pytest.fixture
def providers() -> FakeProviders:
    return FakeProviders(IN_PERSON_PLAN)


@pytest.fixture
def links() -> FakeLinks:
    return FakeLinks()


def _app(tmp_path, data_dir, rsa_key, llm_post, link_check) -> TestClient:
    env = good_env(APP_SECRET_KEY=SECRET, OUTFIT_WEB_DATA=str(data_dir))
    settings = web.load_settings(env, root=tmp_path)
    keys = SigningKeys(settings.access.certs_url, fetch=FakeCerts(rsa_key))
    app = web.create_app(
        settings,
        AccessVerifier(settings.access, keys),
        llm_post=llm_post,
        link_check=link_check,
    )
    return TestClient(app, base_url=ORIGIN, follow_redirects=False)


@pytest.fixture
def client(tmp_path, data_dir, rsa_key, providers, links) -> TestClient:
    return _app(tmp_path, data_dir, rsa_key, providers, links)


def _storage(data_dir: Path, email: str = ALICE):
    return WebStorage(data_dir, SecretBox(SECRET)).for_user(Identity(kind="user", email=email))


def _seed(data_dir: Path, email: str = ALICE, key: bool = True, **prefs: str) -> None:
    store = _storage(data_dir, email)
    closet = UserCloset(store)
    for fields in WARDROBE:
        closet.add(fields)
    store.save_preferences({"location": "02108", "timezone": "UTC", **prefs})
    if key:
        store.add_key("openai", ALICE_KEY)


def _token(client: TestClient, headers: dict, path: str = "/shop") -> str:
    page = client.get(path, headers=headers)
    assert page.status_code == 200, page.text
    return re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text).group(1)


def _post(client: TestClient, headers: dict, path: str, data: dict | None = None, **kw):
    token = _token(client, headers)
    return client.post(
        path,
        data={**(data or {}), "csrf_token": token},
        headers={**headers, "Origin": ORIGIN},
        **kw,
    )


def _start(client: TestClient, headers: dict, **fields: str):
    data = {"mode": "in-person", "budget": "200", "stores": "Uniqlo, J.Crew", **fields}
    return _post(client, headers, "/shop/sessions", data)


def _session_url(res) -> str:
    assert res.status_code == 303, res.text
    url = res.headers["location"]
    assert re.fullmatch(r"/shop/sessions/[0-9a-f]{16}", url), url
    return url


def _judge(client: TestClient, headers: dict, url: str, find: str, price: str, photo=None):
    files = [("photo", photo)] if photo else None
    return _post(client, headers, f"{url}/finds", {"find": find, "price": price}, files=files)


def _prompt(call: dict) -> str:
    return json.dumps(call["body"])


# ---- in person -------------------------------------------------------------------------------


def test_shop_section_is_linked_and_shopping_redirects(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    home = client.get("/", headers=alice).text
    assert 'href="/shop"' in home
    res = client.get("/shopping", headers=alice)
    assert res.status_code == 303 and res.headers["location"] == "/shop"
    page = client.get("/shop", headers=alice).text
    assert 'name="budget"' in page and 'name="stores"' in page and 'href="/shop/online"' in page
    online = client.get("/shop/online", headers=alice).text
    assert 'name="budget"' in online and 'name="wants"' in online and 'name="suggest"' in online


def test_in_person_plan_uses_the_users_key_closet_and_preferences(
    client, rsa_key, data_dir, providers
):
    _seed(data_dir, style="dark academia", fit="relaxed", colors="navy, olive")
    alice = as_user(rsa_key)
    url = _session_url(_start(client, alice))
    page = client.get(url, headers=alice).text
    assert "Uniqlo" in page and "J.Crew" in page and "Merino Crew Sweater" in page
    assert "Your plan" in page
    assert "Planned by your openai key" in page
    # In person never shows a product link, even when the model gives one.
    assert "should-not-be-kept-in-person" not in page
    # The pick plus what it pairs with is one outfit (check_answer), shown as one.
    assert "Wear it with:" in page and "Navy Oxford Shirt (TOP-001)" in page
    assert len(providers.calls) == 1
    call = providers.calls[0]
    assert ALICE_KEY in str(call["headers"])
    prompt = _prompt(call)
    for expected in ("dark academia", "relaxed", "navy, olive", "TOP-001", "Uniqlo", "J.Crew"):
        assert expected in prompt, expected
    assert "tools" not in call["body"]  # in person: no web search


def test_in_person_plan_answers_are_checked_and_fall_back_to_rules(
    client, rsa_key, data_dir, providers
):
    _seed(data_dir)
    providers.answer = {
        "picks": [
            {"name": "Made Up", "category": "top", "store": "Zara", "price": 20},
        ]
    }
    alice = as_user(rsa_key)
    page = client.get(_session_url(_start(client, alice)), headers=alice).text
    assert len(providers.calls) == 2  # one retry after check_plan_answer refused it
    assert "Made Up" not in page
    assert html.escape(FAILED_NOTE) in page and "Planned by the offline rules" in page


def test_without_a_key_in_person_uses_offline_rules(client, rsa_key, data_dir, providers):
    _seed(data_dir, key=False)
    alice = as_user(rsa_key)
    page = client.get(_session_url(_start(client, alice)), headers=alice).text
    assert providers.calls == []
    assert html.escape(NO_KEY_NOTE) in page and "Uniqlo" in page


def test_text_find_verdict_and_buying_track_the_budget(client, rsa_key, data_dir, providers):
    _seed(data_dir)
    alice = as_user(rsa_key)
    url = _session_url(_start(client, alice))
    providers.answer = BUY
    res = _judge(client, alice, url, "Lambswool Crewneck", "50")
    assert res.status_code == 303 and "?find=" in res.headers["location"]
    page = client.get(res.headers["location"], headers=alice).text
    assert "BUY" in page and "Khaki Chinos (BTM-001)" in page
    assert "Buying it leaves $150 of $200" in page
    assert "Judged by your openai key" in page
    prompt = _prompt(providers.calls[-1])
    assert "Lambswool Crewneck" in prompt and "$200 left" in prompt
    bought = re.search(r'action="(/shop/sessions/[0-9a-f]{16}/finds/[0-9a-f]{16}/bought)"', page)
    res = _post(client, alice, bought.group(1))
    assert res.status_code == 303
    page = client.get(res.headers["location"], headers=alice).text
    assert "Spent $50 of $200, $150 left." in page

    # The next verdict is asked against what's left, and over that is always a skip.
    providers.answer = BUY
    res = _judge(client, alice, url, "Cashmere coat $180", "")
    page = client.get(res.headers["location"], headers=alice).text
    assert "SKIP" in page and "over the $150 you have left" in page
    assert "$150 left" in _prompt(providers.calls[-1])
    over = re.search(r"\?find=([0-9a-f]{16})", res.headers["location"]).group(1)
    assert f"/finds/{over}/bought" not in page  # no buy button for what's over the budget
    res = _post(client, alice, f"{url}/finds/{over}/bought")
    assert res.status_code == 409 and "you have left" in res.text

    # Undo a purchase.
    first = re.search(r'action="([^"]+/unbought)"', page).group(1)
    res = _post(client, alice, first)
    page = client.get(res.headers["location"], headers=alice).text
    assert "Spent $0 of $200, $200 left." in page


def test_verdict_answers_are_checked_against_the_closet(client, rsa_key, data_dir, providers):
    _seed(data_dir)
    alice = as_user(rsa_key)
    url = _session_url(_start(client, alice))
    providers.answer = {"verdict": "buy", "reason": "Made up.", "pairs_with": ["TOP-999"]}
    before = len(providers.calls)
    res = _judge(client, alice, url, "grey hoodie", "40")
    page = client.get(res.headers["location"], headers=alice).text
    assert len(providers.calls) - before == 2  # check_verdict refused it, once retried
    assert "TOP-999" not in page and "Made up." not in page
    assert "Judged by the offline rules" in page and html.escape(FAILED_NOTE) in page


@pytest.mark.parametrize(
    ("name", "data", "kind"),
    [("find.jpg", JPEG, "image/jpeg"), ("tag.png", PNG, "image/png"), ("x.webp", WEBP, "")],
)
def test_photo_find_is_sent_to_the_model_and_kept_for_the_user(
    client, rsa_key, data_dir, providers, name, data, kind
):
    _seed(data_dir)
    alice = as_user(rsa_key)
    url = _session_url(_start(client, alice))
    providers.answer = SKIP
    res = _judge(client, alice, url, "Blue Oxford Button-Down", "45", (name, data, kind))
    assert res.status_code == 303
    page = client.get(res.headers["location"], headers=alice).text
    assert "SKIP" in page and "Navy Oxford Shirt (TOP-001)" in page
    body = _prompt(providers.calls[-1])
    assert "photo of it" in body and "base64" in body
    photo = re.search(r'src="(/shop/photos/[0-9a-f]{32}\.(?:jpg|png|webp))"', page).group(1)
    got = client.get(photo, headers=alice)
    assert got.status_code == 200 and got.content == data
    assert got.headers["cache-control"] == "private, no-store"


def test_photo_only_find_needs_a_price_and_bad_photos_are_refused(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    url = _session_url(_start(client, alice))
    res = _judge(client, alice, url, "", "", ("a.jpg", JPEG, "image/jpeg"))
    assert res.status_code == 422 and "Enter the price" in res.text
    res = _judge(client, alice, url, "jacket", "45", ("a.heic", HEIC, "image/heic"))
    assert res.status_code == 415 and "HEIC" in res.text
    res = _judge(client, alice, url, "jacket", "45", ("a.gif", b"GIF89a", "image/gif"))
    assert res.status_code == 415 and "JPEG, PNG or WebP" in res.text
    res = _judge(client, alice, url, "", "")
    assert res.status_code == 422 and "Describe what you found" in res.text
    photos = _storage(data_dir).shopping_dir / "photos"
    assert not photos.exists() or not any(photos.iterdir())


def test_euro_area_budgets_and_prices_take_decimal_commas(client, rsa_key, data_dir, providers):
    _seed(data_dir, country="DE")
    alice = as_user(rsa_key)
    res = _start(client, alice, budget="149.50")
    assert res.status_code == 303  # a decimal point still works
    res = _start(client, alice, budget="viel")
    assert res.status_code == 422 and "like 200 or 149,50, not" in res.text
    url = _session_url(_start(client, alice, budget="149,50", stores="Zara"))
    providers.answer = BUY
    res = _judge(client, alice, url, "Merino crewneck €49,90", "")
    page = client.get(res.headers["location"], headers=alice).text
    assert "Buying it leaves €99.60 of €149.50" in page
    res = _judge(client, alice, url, "Wool scarf", "zwanzig")
    assert res.status_code == 422 and "like 49,90, not" in res.text
    res = _judge(client, alice, url, "Wool scarf", "19,90")
    assert res.status_code == 303


@pytest.mark.parametrize(
    ("country", "budget", "find", "price", "left"),
    [("DE", "149,50 €", "Jeans size 38 €49,90", "49,90 €", "€99.60 of €149.50"),
     ("GB", "150", "Jeans size 32 £40", "£40", "£110 of £150")],
)  # fmt: skip
def test_a_size_beside_a_euro_or_pound_price_is_asked_about(
    client, rsa_key, data_dir, providers, country, budget, find, price, left
):
    _seed(data_dir, country=country)
    alice = as_user(rsa_key)
    url = _session_url(_start(client, alice, budget=budget, stores="Uniqlo"))
    providers.answer = BUY
    res = _judge(client, alice, url, find, "")
    assert res.status_code == 422 and "Enter the price on the tag" in res.text
    res = _judge(client, alice, url, find, price)
    page = client.get(res.headers["location"], headers=alice).text
    assert f"Buying it leaves {left}." in page


@pytest.mark.parametrize(
    ("country", "budget", "store", "find", "left", "example"),
    [("CH", "1'500", "Manor", "coat CHF 1'299.90", "CHF 200.10 of CHF 1,500", "149.50"),
     ("SE", "1 500", "Lindex", "coat 1 299,90 kr", "kr 200.10 of kr 1,500", "149,50"),
     ("NO", "1500,-", "Cubus", "coat kr 1 299", "kr 201 of kr 1,500", "149,50"),
     ("DK", "1.500,00", "Magasin", "coat 1.299,95 kr.", "kr 200.05 of kr 1,500", "149,50"),
     ("JP", "150,000", "GU", "coat 4,990円", "¥145,010 of ¥150,000", "14950"),
     ("IN", "1,50,000", "Myntra", "coat Rs. 1,299/-", "₹148,701 of ₹150,000", "149.50"),
     ("MX", "150,000", "Liverpool", "coat $1,299 MXN", "$148,701 of $150,000", "149.50"),
     ("NZ", "1,500", "Kmart", "coat $85.90", "$1,414.10 of $1,500", "149.50")],
)  # fmt: skip
def test_new_markets_take_local_prices_and_stores(
    client, rsa_key, data_dir, providers, country, budget, store, find, left, example
):
    _seed(data_dir, country=country)
    alice = as_user(rsa_key)
    res = _start(client, alice, budget="lots")
    assert res.status_code == 422 and f"like 200 or {example}, not" in res.text
    url = _session_url(_start(client, alice, budget=budget, stores=store))
    providers.answer = BUY
    res = _judge(client, alice, url, find, "")
    page = client.get(res.headers["location"], headers=alice).text
    assert f"Buying it leaves {left}." in page


def test_bulgaria_shops_online_in_euros_at_euro_area_stores(client, rsa_key, data_dir):
    _seed(data_dir, country="BG")
    alice = as_user(rsa_key)
    url = _session_url(_start(client, alice, mode="online", budget="149,50", wants="jeans"))
    page = client.get(url, headers=alice).text
    assert "€149.50" in page and "$" not in page
    links = set(re.findall(r"site%3A([a-z.]+)", page))
    assert links and links <= {s.domain for s in market_for("DE").stores}


def test_bad_start_input_is_shown_on_the_form(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    res = _start(client, alice, budget="lots")
    assert res.status_code == 422 and "Enter the budget as an amount" in res.text
    assert 'value="Uniqlo, J.Crew"' in res.text  # what was typed is kept
    res = _start(client, alice, stores="")
    assert res.status_code == 422 and "Name at least one store" in res.text
    res = _post(client, alice, "/shop/sessions", {"mode": "online", "budget": "-5"})
    assert res.status_code == 422 and "Shop online" in res.text


# ---- online ----------------------------------------------------------------------------------


def test_online_picks_keep_live_links_and_replace_dead_or_off_domain_ones(
    client, rsa_key, data_dir, providers, links
):
    _seed(data_dir, style="smart casual")
    providers.answer = ONLINE_PLAN
    alice = as_user(rsa_key)
    res = _post(
        client,
        alice,
        "/shop/sessions",
        {"mode": "online", "budget": "160", "wants": "jeans", "suggest": "1"},
    )
    page = client.get(_session_url(res), headers=alice).text
    assert LIVE in page
    assert DEAD not in page and EVIL not in page and "evil.example" not in page
    assert "https://www.uniqlo.com/us/en/search?q=Uniqlo+Vintage+Chinos" in page
    assert "https://www.uniqlo.com/us/en/search?q=Uniqlo+Ankle+Pants" in page
    assert "page checked" in page and "store search" in page
    assert "Uniqlo Vintage Chinos wasn" in page  # says the dead page was swapped
    # Off-domain links are dropped before any request is made to them.
    assert [c[0] for c in links.checked] == [LIVE, DEAD]
    call = providers.calls[-1]
    assert call["body"].get("tools"), "online picks use the provider's web search"
    prompt = _prompt(call)
    assert "jeans" in prompt and "smart casual" in prompt and "shopping online" in prompt
    assert "Picks come to about $129.70 of $160" in page


def test_online_without_suggestions_or_a_key_links_store_searches(
    client, rsa_key, data_dir, providers, links
):
    _seed(data_dir)
    alice = as_user(rsa_key)
    res = _post(client, alice, "/shop/sessions", {"mode": "online", "budget": "150"})
    page = client.get(_session_url(res), headers=alice).text
    assert providers.calls == [] and links.checked == []
    assert html.escape(NO_SUGGEST_NOTE) in page and "store search" in page


def test_stored_links_are_rechecked_before_rendering():
    session = Session(
        ref="0" * 16,
        mode="online",
        budget=10000,
        country="US",
        stores=["Uniqlo"],
        wants="",
        style="",
        plan=ShopPlan(mode="online", budget=10000, stores=["Uniqlo"]),
        created="",
    )

    def pick(url: str, name: str = "Jeans") -> Pick:
        return Pick(name=name, category="bottom", store="Uniqlo", price=100, url=url)

    assert safe_link(pick(LIVE), session) == LIVE
    assert safe_link(pick(EVIL), session) == ""
    assert safe_link(pick("http://www.uniqlo.com/us/en/products/x"), session) == ""
    search = "https://www.uniqlo.com/us/en/search?q=Jeans"
    assert safe_link(pick(search), session) == search
    assert safe_link(pick("https://duckduckgo.com/?q=evil"), session) == ""


def test_wear_with_needs_one_coherent_outfit():
    items = {
        "TOP-001": Item("TOP-001", "Shirt", "top"),
        "BTM-001": Item("BTM-001", "Chinos", "bottom"),
        "SHO-001": Item("SHO-001", "Boots", "shoes"),
    }
    layer = Pick("Sweater", "layer", "Uniqlo", 5000, pairs_with=["TOP-001", "BTM-001"])
    assert wear_with(layer, items) == ["TOP-001", "BTM-001"]
    jeans = Pick("Jeans", "bottom", "Uniqlo", 5000, pairs_with=["TOP-001", "BTM-001"])
    assert wear_with(jeans, items) == []  # two bottoms are alternatives, not an outfit
    assert wear_with(Pick("Hat", "accessory", "Uniqlo", 900), items) == []


# ---- isolation and CSRF --------------------------------------------------------------------


def test_another_users_sessions_finds_and_photos_are_not_found(
    client, rsa_key, data_dir, providers
):
    _seed(data_dir)
    _seed(data_dir, BOB, key=False)
    alice, bob = as_user(rsa_key), as_user(rsa_key, BOB)
    url = _session_url(_start(client, alice, wants="Alice secret sweater"))
    providers.answer = BUY
    res = _judge(client, alice, url, "Alice private find", "50", ("a.png", PNG, "image/png"))
    page = client.get(res.headers["location"], headers=alice).text
    photo = re.search(r'src="(/shop/photos/[^"]+)"', page).group(1)
    bought = re.search(r'action="([^"]+/bought)"', page).group(1)

    bob_shop = client.get("/shop", headers=bob).text
    assert url not in bob_shop and "Alice" not in bob_shop
    for path in (url, f"{url}?find=x", photo):
        res = client.get(path, headers=bob)
        assert res.status_code == 404 and "Alice" not in res.text
    for path in (f"{url}/finds", bought, f"{url}/delete"):
        res = _post(client, bob, path, {"find": "x", "price": "1"})
        assert res.status_code == 404, path
    assert "Alice private find" in client.get(url, headers=alice).text  # untouched

    # A request naming another user is refused outright.
    assert client.get(f"/shop?user={BOB}", headers=alice).status_code == 403
    res = _post(client, alice, "/shop/sessions", {"budget": "50", "stores": "Gap", "owner": BOB})
    assert res.status_code == 403


def test_every_shopping_write_needs_a_csrf_token_and_same_origin(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    url = _session_url(_start(client, alice))
    fields = {"budget": "10", "find": "hat", "price": "10"}
    for path in (
        "/shop/sessions",
        f"{url}/finds",
        f"{url}/finds/{'a' * 16}/bought",
        f"{url}/finds/{'a' * 16}/unbought",
        f"{url}/delete",
    ):
        no_token = client.post(path, data=fields, headers={**alice, "Origin": ORIGIN})
        assert no_token.status_code == 403, path
        token = _token(client, alice)
        cross = client.post(
            path,
            data={**fields, "csrf_token": token},
            headers={**alice, "Origin": "https://evil.example"},
        )
        assert cross.status_code == 403, path
    assert client.get(url, headers=alice).status_code == 200  # nothing was deleted


def test_a_photo_only_find_without_a_model_asks_for_a_description(data_dir):
    shopping = _shopping(data_dir)
    session = shopping.start(
        {"mode": "in-person", "budget": "100", "stores": "Uniqlo", "wants": "tops"}
    )
    _, find = shopping.judge(session.ref, {"price": "20"}, [(".jpg", JPEG)])
    assert find.verdict.verdict == "maybe" and "Describe it" in find.verdict.reason
    assert find.photo and shopping.session(session.ref).finds == [find]


def test_deleting_a_session_removes_its_finds_and_photos(client, rsa_key, data_dir, providers):
    _seed(data_dir)
    alice = as_user(rsa_key)
    url = _session_url(_start(client, alice))
    providers.answer = BUY
    res = _judge(client, alice, url, "scarf", "20", ("a.jpg", JPEG, "image/jpeg"))
    page = client.get(res.headers["location"], headers=alice).text
    photo = re.search(r'src="(/shop/photos/[^"]+)"', page).group(1)
    res = _post(client, alice, f"{url}/delete")
    assert res.status_code == 303 and res.headers["location"] == "/shop?notice=deleted"
    assert client.get(url, headers=alice).status_code == 404
    assert client.get(photo, headers=alice).status_code == 404
    assert not any((_storage(data_dir).shopping_dir / "photos").iterdir())


def _shopping(data_dir: Path, llm_post=None) -> UserShopping:
    return UserShopping(_storage(data_dir), ProviderCatalog(BUILTIN_PROVIDERS), llm_post=llm_post)


def _in_person(shopping: UserShopping, budget: str = "100") -> Session:
    return shopping.start({"mode": "in-person", "budget": budget, "stores": "Uniqlo"})


def _photos(data_dir: Path) -> list[Path]:
    return list((_storage(data_dir).shopping_dir / "photos").iterdir())


def test_a_photo_that_cannot_be_deleted_does_not_keep_the_others(data_dir, monkeypatch, caplog):
    shopping = _shopping(data_dir)
    ref = _in_person(shopping).ref
    names = [
        shopping.judge(ref, {"find": find, "price": "20"}, [(".jpg", JPEG)])[1].photo
        for find in ("navy scarf", "grey hat", "teal tee")
    ]
    real_unlink = Path.unlink

    def in_use(self, missing_ok=False):  # as Windows refuses while a request serves the photo
        if self.name == names[0]:
            raise PermissionError(13, "The file is being used by another process", str(self))
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", in_use)
    with caplog.at_level(logging.DEBUG, logger="outfit_agent"):
        shopping.delete(ref)
    assert [p.name for p in _photos(data_dir)] == [names[0]]
    assert _find_rows(data_dir) == 0
    with pytest.raises(ShopNotFoundError):
        shopping.photo_file(names[0])
    assert "PermissionError" in caplog.text
    assert names[0] not in caplog.text and shopping.photos_dir.parts[-3] not in caplog.text


def _find_rows(data_dir: Path) -> int:
    with closing(sqlite3.connect(_storage(data_dir).db_path)) as conn:
        return conn.execute("SELECT count(*) FROM web_shop_finds").fetchone()[0]


def test_buying_two_finds_at_once_cannot_exceed_the_budget(data_dir, monkeypatch):
    _seed(data_dir, key=False)
    shopping = _shopping(data_dir)
    ref = _in_person(shopping).ref
    finds = [shopping.judge(ref, {"find": name, "price": "60"})[1] for name in ("coat", "boots")]

    # Hold each purchase just after it reads the budget until the other has read it too, or
    # until it's clear the other is waiting for its turn.
    both_read = threading.Barrier(2)
    load = UserShopping._load

    def slow_load(self, closet, session_ref):
        session = load(self, closet, session_ref)
        try:
            both_read.wait(timeout=1)
        except threading.BrokenBarrierError:
            pass
        return session

    def buy(find_ref: str) -> int:
        try:
            shopping.set_bought(ref, find_ref)
        except ShopInputError as e:
            return e.status
        return 200

    with monkeypatch.context() as patch:
        patch.setattr(UserShopping, "_load", slow_load)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(buy, [f.ref for f in finds]))
    assert sorted(results) == [200, 409]
    assert shopping.session(ref).spent == 60_00


@pytest.mark.parametrize(
    ("find", "price"), [("jacket", "9" * 20), ("jacket $" + "9" * 20, ""), ("jacket", "100000.01")]
)
def test_an_oversized_price_is_a_form_error(client, rsa_key, data_dir, find, price):
    _seed(data_dir, key=False)
    alice = as_user(rsa_key)
    url = _session_url(_start(client, alice))
    res = _judge(client, alice, url, find, price, ("a.jpg", JPEG, "image/jpeg"))
    assert res.status_code == 422 and "That price is too large" in res.text
    photos = _storage(data_dir).shopping_dir / "photos"
    assert not photos.exists() or not any(photos.iterdir())


def test_the_price_limit_follows_the_markets_currency(client, rsa_key, data_dir):
    _seed(data_dir, key=False, country="JP")
    alice = as_user(rsa_key)
    url = _session_url(_start(client, alice, budget="200000", stores="Uniqlo"))
    assert _judge(client, alice, url, "coat", "150000").status_code == 303


def test_a_find_is_not_saved_when_its_session_is_deleted_during_the_verdict(data_dir):
    _seed(data_dir)
    providers = FakeProviders(IN_PERSON_PLAN)
    ref = _in_person(_shopping(data_dir, providers)).ref
    providers.answer = BUY

    def delete_then_answer(*args, **kw):
        _shopping(data_dir).delete(ref)
        return providers(*args, **kw)

    with pytest.raises(ShopNotFoundError):
        _shopping(data_dir, delete_then_answer).judge(
            ref, {"find": "scarf", "price": "20"}, [(".jpg", JPEG)]
        )
    assert _find_rows(data_dir) == 0
    assert _photos(data_dir) == []


def test_a_find_that_cannot_be_saved_leaves_no_photo(data_dir):
    _seed(data_dir, key=False)
    shopping = _shopping(data_dir)
    ref = _in_person(shopping).ref
    with closing(sqlite3.connect(_storage(data_dir).db_path)) as conn:
        conn.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON web_shop_finds "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
    with pytest.raises(sqlite3.Error, match="refused"):
        shopping.judge(ref, {"find": "scarf", "price": "20"}, [(".jpg", JPEG)])
    assert _photos(data_dir) == []


def test_a_find_saved_while_its_session_is_deleted_leaves_no_photo(data_dir, monkeypatch):
    _seed(data_dir, key=False)
    shopping = _shopping(data_dir)
    ref = _in_person(shopping).ref
    load = UserShopping._load
    deleting = threading.get_ident()

    def judge() -> None:
        with pytest.raises(ShopNotFoundError):
            shopping.judge(ref, {"find": "scarf", "price": "20"}, [(".jpg", JPEG)])

    with ThreadPoolExecutor(1) as pool:
        saves = []

        def load_then_judge(self, closet, session_ref):
            session = load(self, closet, session_ref)
            if threading.get_ident() == deleting:
                saves.append(pool.submit(judge))
                wait(saves, timeout=1)  # a save either lands now or waits for the delete
            return session

        with monkeypatch.context() as patch:
            patch.setattr(UserShopping, "_load", load_then_judge)
            shopping.delete(ref)
            saves[0].result()
    assert _find_rows(data_dir) == 0
    assert _photos(data_dir) == []


def test_keys_used_for_shopping_are_redacted_from_logs(tmp_path, data_dir, rsa_key, caplog):
    _seed(data_dir)
    leaky = logging.getLogger("outfit_agent.web_shop")

    def logging_post(url: str, data: bytes, headers: dict, **kw: object) -> bytes:
        leaky.warning("calling %s with %s", url, headers["Authorization"])
        return FakeProviders(IN_PERSON_PLAN)(url, data, headers, **kw)

    test = _app(tmp_path, data_dir, rsa_key, logging_post, FakeLinks())
    with caplog.at_level(logging.WARNING, logger="outfit_agent.web_shop"):
        res = _start(test, as_user(rsa_key))
    assert res.status_code == 303
    assert "calling https://api.openai.com" in caplog.text
    assert ALICE_KEY not in caplog.text and "[REDACTED]" in caplog.text


# ---- the shared shopping code ----------------------------------------------------------------


def test_judge_find_sends_photos_only_when_given(tmp_path):
    items = [Item("BTM-001", "Chinos", "bottom"), Item("TOP-001", "Shirt", "top")]
    req = ShopRequest(
        mode="in-person",
        budget=20000,
        items=items,
        day=date(2026, 12, 13),
        stores=parse_stores("Uniqlo"),
    )
    chain = FakeChain(BUY, BUY, name="fake")
    judge_find("wool sweater", 5000, 20000, req, chain)
    assert chain.images == [None] and "photo" not in chain.prompts[0]
    photo = tmp_path / "find.jpg"
    photo.write_bytes(JPEG)
    verdict = judge_find("", 5000, 20000, req, chain, images=[photo])
    assert chain.images[-1] == [photo] and "photo of it" in chain.prompts[-1]
    assert verdict.verdict == "buy" and verdict.pairs_with == ["BTM-001"]


def test_a_refused_find_keeps_what_was_typed(client, rsa_key, data_dir):
    _seed(data_dir, key=False)
    alice = as_user(rsa_key)
    url = _session_url(_start(client, alice))
    kept = 'value="navy &quot;chore&quot; coat"'
    res = _judge(client, alice, url, 'navy "chore" coat', "lots")
    assert res.status_code == 422 and kept in res.text and 'value="lots"' in res.text
    res = _judge(client, alice, url, 'navy "chore" coat', "45", ("a.gif", b"GIF89a", "image/gif"))
    assert res.status_code == 415 and kept in res.text and 'value="45"' in res.text
    assert kept not in client.get(url, headers=alice).text
